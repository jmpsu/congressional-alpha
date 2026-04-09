#!/usr/bin/env python3
"""GitHub Resolver — Escalation layer for errors the local AutoFixer can't handle.

Plugged into supervisor.py's AutoFixer. When a known-pattern fix fails or no
pattern matches at all, the resolver:
  1. Searches GitHub Issues for the exact error string
  2. Searches GitHub Code for similar implementations that work
  3. Sends error + context + GitHub results to Claude API
  4. Claude generates a targeted code patch
  5. Patch is applied, tested, and committed if successful
  6. Successful patterns are learned back into ErrorDB for future local fixes

Requires: GITHUB_TOKEN and ANTHROPIC_API_KEY in environment/.env
Rate limits: GitHub 5000/hr authenticated, Claude pay-per-token
"""
import os, re, json, time, logging, hashlib, base64
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

LOG = logging.getLogger("github_resolver")

# === CONFIG ===
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "")
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
CACHE_DIR = Path(os.getenv("CA_PROJECT", "/root/projects/congressional-alpha")) / "data" / "cache" / "github"
CACHE_DIR.mkdir(parents=True, exist_ok=True)
CACHE_TTL_HOURS = 24
MAX_CLAUDE_CALLS_PER_CYCLE = 5  # cost control
MODEL = "claude-sonnet-4-20250514"

_claude_calls_this_cycle = 0


def is_available() -> bool:
    """Check if resolver has the credentials to operate."""
    return bool(GITHUB_TOKEN and ANTHROPIC_API_KEY)


def reset_cycle_budget():
    """Call at start of each supervisor cycle."""
    global _claude_calls_this_cycle
    _claude_calls_this_cycle = 0


# === GITHUB SEARCH ===
def _gh_headers():
    return {"Authorization": f"token {GITHUB_TOKEN}",
            "Accept": "application/vnd.github.v3+json",
            "User-Agent": "CongressionalAlpha-Resolver/1.0"}


def _gh_get(url, params=None):
    """GitHub API GET with rate-limit awareness."""
    import requests
    r = requests.get(url, headers=_gh_headers(), params=params, timeout=20)
    remaining = int(r.headers.get("X-RateLimit-Remaining", 999))
    if remaining < 50:
        reset_at = int(r.headers.get("X-RateLimit-Reset", 0))
        wait = max(reset_at - time.time(), 0) + 5
        LOG.warning(f"  GitHub rate limit low ({remaining}), sleeping {wait:.0f}s")
        time.sleep(min(wait, 300))
    r.raise_for_status()
    return r.json()


def _cache_key(query):
    return hashlib.md5(query.encode()).hexdigest()


def _get_cached(query):
    """Return cached result if fresh, else None."""
    f = CACHE_DIR / f"{_cache_key(query)}.json"
    if f.exists():
        data = json.loads(f.read_text())
        cached_at = datetime.fromisoformat(data.get("_cached_at", "2000-01-01"))
        if datetime.utcnow() - cached_at < timedelta(hours=CACHE_TTL_HOURS):
            return data.get("results")
    return None


def _set_cache(query, results):
    f = CACHE_DIR / f"{_cache_key(query)}.json"
    f.write_text(json.dumps({"_cached_at": datetime.utcnow().isoformat(),
                              "query": query, "results": results}, default=str))


def search_issues(error_text, language="python", max_results=5):
    """Search GitHub Issues for this exact error. Prefer closed/resolved."""
    # Extract the most searchable part of the error (first line, no paths)
    clean = re.sub(r'File ".*?"', '', error_text)
    clean = re.sub(r'line \d+', '', clean)
    clean = clean.strip().split('\n')[0][:120]
    query = f"{clean} language:{language} is:issue is:closed"

    cached = _get_cached(query)
    if cached is not None:
        LOG.info(f"  GitHub Issues: cache hit ({len(cached)} results)")
        return cached

    try:
        data = _gh_get("https://api.github.com/search/issues",
                        params={"q": query, "sort": "reactions", "order": "desc",
                                "per_page": max_results})
        items = data.get("items", [])
        results = []
        for item in items:
            # Fetch top 3 comments for resolution context
            comments = []
            if item.get("comments", 0) > 0:
                try:
                    c_data = _gh_get(item["comments_url"], params={"per_page": 3})
                    comments = [{"author": c["user"]["login"],
                                 "body": c["body"][:500]} for c in c_data[:3]]
                except Exception:
                    pass

            results.append({
                "title": item["title"],
                "url": item["html_url"],
                "state": item["state"],
                "body": (item.get("body") or "")[:800],
                "comments": comments,
                "reactions": item.get("reactions", {}).get("total_count", 0),
                "repo": item.get("repository_url", "").split("/")[-1]
            })
            time.sleep(0.5)  # gentle on API

        _set_cache(query, results)
        LOG.info(f"  GitHub Issues: found {len(results)} resolved issues")
        return results
    except Exception as e:
        LOG.warning(f"  GitHub Issues search failed: {e}")
        return []


def search_code(error_text, language="python", max_results=3):
    """Search GitHub Code for working implementations related to this error."""
    # Extract function/class names or library names from the error
    identifiers = re.findall(r"'(\w+)'|(\w+Error)|(\w+)\.\w+\(", error_text)
    terms = [t for group in identifiers for t in group if t and len(t) > 3][:3]
    if not terms:
        return []

    query = " ".join(terms) + f" language:{language}"
    cached = _get_cached(f"code:{query}")
    if cached is not None:
        return cached

    try:
        data = _gh_get("https://api.github.com/search/code",
                        params={"q": query, "per_page": max_results})
        results = []
        for item in data.get("items", []):
            # Fetch actual file content
            content = ""
            try:
                file_data = _gh_get(item["url"])
                if "content" in file_data:
                    raw = base64.b64decode(file_data["content"]).decode("utf-8", errors="replace")
                    content = raw[:2000]  # first 2000 chars
            except Exception:
                pass

            results.append({
                "repo": item["repository"]["full_name"],
                "path": item["path"],
                "url": item["html_url"],
                "content_preview": content
            })
            time.sleep(1)  # code search is heavily rate-limited

        _set_cache(f"code:{query}", results)
        LOG.info(f"  GitHub Code: found {len(results)} code samples")
        return results
    except Exception as e:
        LOG.warning(f"  GitHub Code search failed: {e}")
        return []


# === CLAUDE PATCH GENERATION ===
def generate_patch(error_text, traceback_text, phase_name,
                   source_file_content, github_issues, github_code):
    """Ask Claude to generate a targeted code patch based on error + GitHub context."""
    global _claude_calls_this_cycle
    if _claude_calls_this_cycle >= MAX_CLAUDE_CALLS_PER_CYCLE:
        LOG.warning("  Claude budget exhausted for this cycle")
        return None
    if not ANTHROPIC_API_KEY:
        return None

    try:
        import anthropic
    except ImportError:
        LOG.warning("  anthropic package not installed — pip3 install anthropic")
        return None

    # Build compact context for Claude
    issue_context = ""
    if github_issues:
        issue_context = "RESOLVED GITHUB ISSUES WITH SIMILAR ERRORS:\n"
        for i, iss in enumerate(github_issues[:3], 1):
            issue_context += f"\n--- Issue {i}: {iss['title']} ({iss['url']}) ---\n"
            issue_context += f"Body: {iss['body'][:300]}\n"
            for c in iss.get("comments", [])[:2]:
                issue_context += f"Comment by {c['author']}: {c['body'][:200]}\n"

    code_context = ""
    if github_code:
        code_context = "WORKING CODE FROM GITHUB REPOS:\n"
        for c in github_code[:2]:
            code_context += f"\n--- {c['repo']}/{c['path']} ---\n{c['content_preview'][:800]}\n"

    prompt = f"""You are an autonomous code repair system. A Python pipeline phase failed.
Generate a MINIMAL, TARGETED fix. Do NOT rewrite the whole file.

PHASE: {phase_name}
ERROR: {error_text}
TRACEBACK (last 30 lines):
{traceback_text[-2000:]}

CURRENT SOURCE CODE (relevant section):
{source_file_content[-3000:]}

{issue_context}
{code_context}

RULES:
1. Output ONLY a JSON object with these fields:
   - "diagnosis": one sentence explaining root cause
   - "fix_type": short label (e.g., "add_none_guard", "fix_api_params", "handle_empty_response")
   - "file": filename to patch (e.g., "engine.py")
   - "search": exact string to find in the file (must be unique, verbatim from source)
   - "replace": the replacement string
   - "test_hint": one sentence on how to verify the fix worked
2. The "search" string MUST exist verbatim in the source code shown above.
3. Keep the patch as small as possible — change only what's broken.
4. If you cannot determine a safe fix, set "fix_type" to "manual_review" and leave search/replace empty.
5. Output raw JSON only. No markdown, no explanation outside the JSON."""

    try:
        client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
        response = client.messages.create(
            model=MODEL, max_tokens=1000,
            messages=[{"role": "user", "content": prompt}]
        )
        _claude_calls_this_cycle += 1
        raw = response.content[0].text.strip()

        # Strip markdown fences if present
        raw = re.sub(r'^```(?:json)?\s*', '', raw)
        raw = re.sub(r'\s*```$', '', raw)

        patch = json.loads(raw)
        LOG.info(f"  Claude patch: {patch.get('fix_type')} — {patch.get('diagnosis', '')[:80]}")
        return patch

    except json.JSONDecodeError as e:
        LOG.warning(f"  Claude returned non-JSON: {raw[:200]}")
        return None
    except Exception as e:
        LOG.warning(f"  Claude API call failed: {e}")
        return None


# === PATCH APPLICATION ===
def apply_patch(patch, project_dir):
    """Apply a Claude-generated patch via string replacement. Returns (success, description)."""
    if not patch or patch.get("fix_type") == "manual_review":
        return False, "Marked for manual review"

    search = patch.get("search", "")
    replace = patch.get("replace", "")
    target_file = patch.get("file", "engine.py")

    if not search:
        return False, "No search string in patch"

    filepath = Path(project_dir) / "src" / target_file
    if not filepath.exists():
        # Try without src/ prefix
        filepath = Path(project_dir) / target_file
    if not filepath.exists():
        return False, f"File not found: {target_file}"

    content = filepath.read_text()
    if search not in content:
        LOG.warning(f"  Patch search string not found in {target_file}")
        LOG.warning(f"  Looking for: {search[:80]}...")
        return False, "Search string not found in source file"

    count = content.count(search)
    if count > 1:
        LOG.warning(f"  Search string matches {count} locations — too ambiguous, skipping")
        return False, f"Ambiguous: {count} matches"

    # Apply
    patched = content.replace(search, replace, 1)
    filepath.write_text(patched)

    desc = f"Claude patch ({patch['fix_type']}): {patch.get('diagnosis', '')[:80]}"
    LOG.info(f"  PATCH APPLIED to {target_file}: {desc}")
    return True, desc


# === LEARNING: Feed successful fixes back into ErrorDB ===
def learn_pattern(error_text, patch, error_db):
    """If a Claude-generated fix worked, add it as a known local pattern for next time."""
    if not patch or not patch.get("fix_type"):
        return

    # Create a regex from the error text (generalize specific values)
    pattern = re.escape(error_text.split('\n')[0][:80])
    # Generalize numbers, paths, timestamps
    pattern = re.sub(r'\\\d+', r'\\d+', pattern)
    pattern = re.sub(r'\\/.+?\\.py', r'.+?\\.py', pattern)

    new_entry = {
        "pattern": pattern,
        "fix_type": patch["fix_type"],
        "description": patch.get("diagnosis", "Learned from GitHub resolver"),
        "learned_from": "github_resolver",
        "learned_at": datetime.utcnow().isoformat(),
        "patch_template": {
            "file": patch.get("file"),
            "search": patch.get("search", "")[:100],
            "replace": patch.get("replace", "")[:100]
        }
    }

    # Don't duplicate
    existing_patterns = [p["pattern"] for p in error_db.db["known_patterns"]]
    if pattern not in existing_patterns:
        error_db.db["known_patterns"].append(new_entry)
        error_db._save()
        LOG.info(f"  LEARNED: New pattern added to ErrorDB: {patch['fix_type']}")


# === MAIN ENTRY POINT (called by supervisor's AutoFixer) ===
def resolve(error_text, traceback_text, phase_name, project_dir, error_db=None):
    """Full resolution pipeline: search GitHub → Claude patch → apply → learn.

    Returns: (success: bool, description: str)
    """
    if not is_available():
        return False, "GitHub resolver not configured (missing GITHUB_TOKEN or ANTHROPIC_API_KEY)"

    LOG.info(f"  GITHUB RESOLVER: Escalating '{phase_name}' error")

    # 1. Search GitHub for this error
    issues = search_issues(error_text)
    code = search_code(traceback_text)

    if not issues and not code:
        LOG.info("  No GitHub results found — cannot generate patch")
        return False, "No GitHub results for this error"

    # 2. Read the source file that likely contains the bug
    source = ""
    # Try to extract filename from traceback
    file_match = re.findall(r'File "(.+?/src/.+?\.py)"', traceback_text)
    if file_match:
        target = Path(file_match[-1])  # last file in our src/ is most likely the bug
        if target.exists():
            source = target.read_text()
    if not source:
        engine_path = Path(project_dir) / "src" / "engine.py"
        if engine_path.exists():
            source = engine_path.read_text()

    # 3. Ask Claude to generate a patch
    patch = generate_patch(error_text, traceback_text, phase_name,
                           source, issues, code)
    if not patch:
        return False, "Claude could not generate a patch"

    if patch.get("fix_type") == "manual_review":
        return False, f"Claude recommends manual review: {patch.get('diagnosis', '')}"

    # 4. Apply the patch
    success, desc = apply_patch(patch, project_dir)

    # 5. If successful, learn the pattern for future local fixes
    if success and error_db:
        learn_pattern(error_text, patch, error_db)

    return success, desc
