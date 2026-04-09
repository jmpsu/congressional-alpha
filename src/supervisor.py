#!/usr/bin/env python3
"""Supervisor — Self-healing autonomous pipeline runner.
Wraps engine.py with: retry logic, error diagnosis, auto-fix, version tagging,
health checks, and notification. Designed to run unattended via systemd.

Architecture:
  systemd → supervisor.py (loop) → engine.py (phases)
       ↓            ↓                    ↓
    watchdog    error_db.json      output/*.json
       ↓            ↓
    auto-fix    git commit + tag
       ↓ (escalation if local fix fails)
    github_resolver.py → GitHub Issues/Code search → Claude API → patch → learn
"""
import subprocess, json, time, os, sys, hashlib, traceback, re, shutil
from datetime import datetime, timedelta
from pathlib import Path
from dataclasses import dataclass, field, asdict
from typing import Optional
import logging

# === CONFIG ===
PROJECT = Path(os.getenv("CA_PROJECT", "/root/projects/congressional-alpha"))
SRC = PROJECT / "src"
OUT = PROJECT / "output"
LOGS = PROJECT / "logs"
ERROR_DB = PROJECT / "data" / "cache" / "error_db.json"
HEALTH_FILE = OUT / "health.json"
for d in [OUT, LOGS, ERROR_DB.parent]: d.mkdir(parents=True, exist_ok=True)

LOG_FILE = LOGS / f"supervisor_{datetime.now().strftime('%Y%m%d')}.log"
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.FileHandler(LOG_FILE), logging.StreamHandler()]
)
LOG = logging.getLogger("supervisor")

MAX_RETRIES = 3
RETRY_BACKOFF = [30, 120, 600]  # seconds between retries
CYCLE_INTERVAL = 3600  # full pipeline re-run interval (1 hour)
MAX_AUTO_FIXES = 10  # safety valve — stop after this many auto-fix commits per cycle

# === ERROR DATABASE ===
class ErrorDB:
    """Persistent error tracking with pattern matching for auto-fix."""
    def __init__(self, path=ERROR_DB):
        self.path = Path(path)
        self.db = self._load()

    def _load(self):
        if self.path.exists():
            return json.loads(self.path.read_text())
        return {"errors": [], "fixes_applied": [], "known_patterns": self._default_patterns()}

    def _default_patterns(self):
        """Known error → fix mappings. Grows over time."""
        return [
            {
                "pattern": "ModuleNotFoundError: No module named '(\\w+)'",
                "fix_type": "pip_install",
                "description": "Missing Python package"
            },
            {
                "pattern": "ConnectionError|MaxRetryError|Timeout|ReadTimeout",
                "fix_type": "retry_with_backoff",
                "description": "Network transient failure"
            },
            {
                "pattern": "HTTPError.*429",
                "fix_type": "increase_rate_limit",
                "description": "Rate limited — slow down"
            },
            {
                "pattern": "HTTPError.*403",
                "fix_type": "rotate_user_agent",
                "description": "Forbidden — change UA or endpoint"
            },
            {
                "pattern": "JSONDecodeError",
                "fix_type": "handle_non_json_response",
                "description": "Endpoint returned non-JSON (HTML error page?)"
            },
            {
                "pattern": "KeyError: '(\\w+)'",
                "fix_type": "add_safe_get",
                "description": "Missing key in API response — schema changed"
            },
            {
                "pattern": "ConvergenceWarning|not converge",
                "fix_type": "increase_iterations",
                "description": "ML model didn't converge — increase n_iter"
            },
            {
                "pattern": "ValueError: could not convert string to float",
                "fix_type": "add_data_cleaning",
                "description": "Dirty data from source"
            },
            {
                "pattern": "FileNotFoundError",
                "fix_type": "create_missing_dirs",
                "description": "Missing directory or upstream dependency"
            },
            {
                "pattern": "PermissionError",
                "fix_type": "fix_permissions",
                "description": "File permission issue"
            },
            {
                "pattern": "AttributeError: 'NoneType'",
                "fix_type": "add_none_guard",
                "description": "Upstream returned None — add guard"
            },
            {
                "pattern": "IndexError: (list|index)",
                "fix_type": "add_bounds_check",
                "description": "Empty result set — add length check"
            },
        ]

    def record_error(self, phase, error_text, traceback_text=""):
        entry = {
            "ts": datetime.utcnow().isoformat(),
            "phase": phase,
            "error": error_text[:500],
            "traceback": traceback_text[:2000],
            "matched_pattern": None,
            "fix_applied": None,
            "resolved": False
        }
        # Match against known patterns
        for p in self.db["known_patterns"]:
            if re.search(p["pattern"], error_text + traceback_text, re.IGNORECASE):
                entry["matched_pattern"] = p["pattern"]
                entry["fix_applied"] = p["fix_type"]
                break
        self.db["errors"].append(entry)
        self._save()
        return entry

    def record_fix(self, fix_type, description, success):
        self.db["fixes_applied"].append({
            "ts": datetime.utcnow().isoformat(),
            "fix_type": fix_type,
            "description": description,
            "success": success
        })
        self._save()

    def get_error_frequency(self, phase, window_hours=24):
        cutoff = (datetime.utcnow() - timedelta(hours=window_hours)).isoformat()
        return len([e for e in self.db["errors"] if e["phase"] == phase and e["ts"] > cutoff])

    def _save(self):
        # Keep last 500 errors to prevent unbounded growth
        self.db["errors"] = self.db["errors"][-500:]
        self.db["fixes_applied"] = self.db["fixes_applied"][-200:]
        self.path.write_text(json.dumps(self.db, indent=2, default=str))


# === AUTO-FIX ENGINE ===
class AutoFixer:
    """Applies automatic fixes based on error patterns.
    Escalates to GitHub resolver when local patterns fail."""
    def __init__(self, error_db: ErrorDB):
        self.edb = error_db
        self.fixes_this_cycle = 0
        # Initialize GitHub resolver if available
        try:
            from github_resolver import is_available, resolve, reset_cycle_budget
            self._gh_available = is_available()
            self._gh_resolve = resolve
            reset_cycle_budget()
            if self._gh_available:
                LOG.info("  GitHub resolver: ACTIVE")
            else:
                LOG.info("  GitHub resolver: credentials missing — local fixes only")
        except ImportError:
            self._gh_available = False
            self._gh_resolve = None
            LOG.info("  GitHub resolver: not installed — local fixes only")

    def can_fix(self):
        return self.fixes_this_cycle < MAX_AUTO_FIXES

    def apply_fix(self, error_entry) -> bool:
        fix_type = error_entry.get("fix_applied")
        if not fix_type or not self.can_fix():
            return False

        LOG.info(f"  AUTO-FIX: Attempting {fix_type}")
        success = False
        desc = ""

        try:
            if fix_type == "pip_install":
                module = re.search(r"No module named '(\w+)'", error_entry["error"])
                if module:
                    pkg = module.group(1)
                    # Map common module names to pip package names
                    pkg_map = {"cv2": "opencv-python", "sklearn": "scikit-learn",
                               "yaml": "pyyaml", "bs4": "beautifulsoup4"}
                    pip_pkg = pkg_map.get(pkg, pkg)
                    result = subprocess.run(
                        ["pip3", "install", pip_pkg, "--break-system-packages"],
                        capture_output=True, text=True, timeout=120)
                    success = result.returncode == 0
                    desc = f"pip3 install {pip_pkg}: {'OK' if success else result.stderr[:200]}"

            elif fix_type == "increase_rate_limit":
                # Patch engine.py to increase sleep times
                engine = SRC / "engine.py"
                content = engine.read_text()
                patched = content.replace("time.sleep(2)", "time.sleep(5)")
                patched = patched.replace("time.sleep(1)", "time.sleep(3)")
                if patched != content:
                    engine.write_text(patched)
                    success = True
                    desc = "Increased all sleep() intervals (2→5, 1→3)"

            elif fix_type == "rotate_user_agent":
                engine = SRC / "engine.py"
                content = engine.read_text()
                new_ua = f'"User-Agent": "Mozilla/5.0 (Research Bot {datetime.now().strftime("%H%M")})"'
                patched = re.sub(r'"User-Agent":\s*"[^"]*"', new_ua, content, count=1)
                if patched != content:
                    engine.write_text(patched)
                    success = True
                    desc = f"Rotated User-Agent to {new_ua[:60]}"

            elif fix_type == "increase_iterations":
                engine = SRC / "engine.py"
                content = engine.read_text()
                patched = content.replace("n_iter=200", "n_iter=500")
                if patched != content:
                    engine.write_text(patched)
                    success = True
                    desc = "Increased HMM n_iter 200→500"

            elif fix_type == "create_missing_dirs":
                for d in [OUT, LOGS, PROJECT/"data"/"raw", PROJECT/"data"/"parsed", PROJECT/"data"/"cache"]:
                    d.mkdir(parents=True, exist_ok=True)
                success = True
                desc = "Recreated all required directories"

            elif fix_type == "fix_permissions":
                subprocess.run(["chmod", "-R", "755", str(PROJECT)], capture_output=True)
                success = True
                desc = "chmod -R 755 on project directory"

            elif fix_type == "retry_with_backoff":
                # Not a code fix — just signals the supervisor to retry
                success = True
                desc = "Marked for retry with backoff"

            elif fix_type == "handle_non_json_response":
                # Add .text fallback where .json() is called
                engine = SRC / "engine.py"
                content = engine.read_text()
                if "r.json()" in content and "try:" not in content.split("r.json()")[0][-100:]:
                    LOG.info("  JSON fix requires manual review — error logged")
                desc = "JSON handling — logged for review"

            elif fix_type in ("add_safe_get", "add_none_guard", "add_bounds_check", "add_data_cleaning"):
                # These require targeted code edits — escalate to GitHub resolver
                if self._gh_available and self._gh_resolve:
                    LOG.info(f"  Escalating '{fix_type}' to GitHub resolver...")
                    gh_success, gh_desc = self._gh_resolve(
                        error_entry.get("error", ""),
                        error_entry.get("traceback", ""),
                        error_entry.get("phase", "unknown"),
                        str(PROJECT),
                        self.edb
                    )
                    success = gh_success
                    desc = f"GitHub resolver: {gh_desc}"
                else:
                    desc = f"{fix_type}: No GitHub resolver — logged for manual review"
                    success = False

        except Exception as e:
            desc = f"Fix attempt failed: {e}"
            success = False

        self.edb.record_fix(fix_type, desc, success)
        if success:
            self.fixes_this_cycle += 1
            LOG.info(f"  AUTO-FIX SUCCESS: {desc}")
            self._git_commit(f"autofix: {fix_type} — {desc[:80]}")
        else:
            LOG.warning(f"  AUTO-FIX FAILED: {desc}")

        return success

    def _git_commit(self, message):
        try:
            subprocess.run(["git", "add", "-A"], cwd=PROJECT, capture_output=True, timeout=10)
            subprocess.run(["git", "commit", "-m", message], cwd=PROJECT, capture_output=True, timeout=10)
            LOG.info(f"  GIT: {message}")
        except Exception:
            pass


# === PHASE RUNNER WITH SELF-HEALING ===
@dataclass
class PhaseResult:
    name: str
    status: str = "pending"  # pending, running, success, failed, skipped
    attempts: int = 0
    error: str = ""
    output_file: str = ""
    duration_sec: float = 0
    auto_fixed: bool = False

def run_phase(phase_name, phase_func, error_db, fixer, depends_on=None, results=None):
    """Run a single pipeline phase with retry, error diagnosis, and auto-fix."""
    # Check dependencies
    if depends_on and results:
        for dep in depends_on:
            if dep in results and results[dep].status != "success":
                LOG.warning(f"  SKIP {phase_name}: dependency '{dep}' not satisfied")
                return PhaseResult(phase_name, "skipped", error=f"blocked by {dep}")

    # Check if this phase is failing too often (circuit breaker)
    if error_db.get_error_frequency(phase_name, window_hours=1) > 10:
        LOG.warning(f"  CIRCUIT BREAKER: {phase_name} failed >10 times in last hour — skipping")
        return PhaseResult(phase_name, "skipped", error="circuit breaker tripped")

    result = PhaseResult(phase_name, "running")
    for attempt in range(MAX_RETRIES):
        result.attempts = attempt + 1
        start = time.time()
        try:
            LOG.info(f"{'='*40}")
            LOG.info(f"PHASE: {phase_name} (attempt {attempt+1}/{MAX_RETRIES})")
            output = phase_func()
            result.duration_sec = round(time.time() - start, 1)

            # Validate output
            if output is None:
                raise ValueError("Phase returned None")
            if isinstance(output, dict) and "error" in output and not any(k for k in output if k != "error"):
                raise RuntimeError(f"Phase returned only error: {output['error']}")

            result.status = "success"
            LOG.info(f"  OK: {phase_name} in {result.duration_sec}s")
            return result

        except Exception as e:
            result.duration_sec = round(time.time() - start, 1)
            tb = traceback.format_exc()
            result.error = str(e)[:500]
            LOG.error(f"  FAIL: {phase_name} attempt {attempt+1}: {e}")

            # Record and diagnose
            entry = error_db.record_error(phase_name, str(e), tb)

            # Attempt auto-fix (local patterns first)
            if entry.get("fix_applied") and fixer.can_fix():
                fixed = fixer.apply_fix(entry)
                if fixed:
                    result.auto_fixed = True
                    LOG.info(f"  Auto-fix applied — retrying immediately")
                    continue  # Retry immediately after fix

            # ESCALATION: If no local pattern matched OR local fix failed,
            # try GitHub resolver (searches GitHub Issues + Claude API patch)
            if not entry.get("fix_applied") and fixer._gh_available and fixer._gh_resolve and fixer.can_fix():
                LOG.info(f"  No local pattern — escalating to GitHub resolver")
                gh_success, gh_desc = fixer._gh_resolve(
                    str(e), tb, phase_name, str(PROJECT), error_db
                )
                if gh_success:
                    result.auto_fixed = True
                    fixer.fixes_this_cycle += 1
                    fixer._git_commit(f"github-fix: {phase_name} — {gh_desc[:80]}")
                    LOG.info(f"  GitHub resolver succeeded — retrying immediately")
                    continue

            # Backoff before retry
            if attempt < MAX_RETRIES - 1:
                wait = RETRY_BACKOFF[min(attempt, len(RETRY_BACKOFF)-1)]
                LOG.info(f"  Waiting {wait}s before retry...")
                time.sleep(wait)

    result.status = "failed"
    return result


# === HEALTH MONITOR ===
def write_health(phase_results, cycle_num, cycle_start):
    """Write machine-readable health status for external monitoring."""
    phases = {r.name: asdict(r) for r in phase_results}
    succeeded = sum(1 for r in phase_results if r.status == "success")
    failed = sum(1 for r in phase_results if r.status == "failed")
    skipped = sum(1 for r in phase_results if r.status == "skipped")
    total = len(phase_results)

    health = {
        "timestamp": datetime.utcnow().isoformat(),
        "cycle": cycle_num,
        "cycle_started": cycle_start,
        "uptime_seconds": round(time.time() - SUPERVISOR_START, 1),
        "summary": {
            "total": total, "succeeded": succeeded,
            "failed": failed, "skipped": skipped,
            "health_pct": round(succeeded / max(total, 1) * 100, 1)
        },
        "phases": phases,
        "auto_fixes_this_cycle": sum(1 for r in phase_results if r.auto_fixed),
    }

    HEALTH_FILE.write_text(json.dumps(health, indent=2, default=str))

    # Also write one-liner for quick SSH check
    status_line = (f"[Cycle {cycle_num}] {succeeded}/{total} OK, "
                   f"{failed} FAIL, {skipped} SKIP | "
                   f"{datetime.utcnow().strftime('%H:%M:%S UTC')}")
    (OUT / "status.txt").write_text(status_line)
    LOG.info(f"HEALTH: {status_line}")
    return health


# === VERSION TAGGING ===
def tag_successful_run(cycle_num, health_pct):
    """Git tag successful runs for rollback capability."""
    if health_pct < 50:
        return  # Don't tag broken runs
    tag = f"run-{datetime.now().strftime('%Y%m%d-%H%M')}-c{cycle_num}-h{int(health_pct)}"
    try:
        subprocess.run(["git", "add", "-A"], cwd=PROJECT, capture_output=True, timeout=10)
        subprocess.run(["git", "commit", "-m", f"cycle {cycle_num}: {health_pct}% healthy"],
                       cwd=PROJECT, capture_output=True, timeout=10)
        subprocess.run(["git", "tag", tag], cwd=PROJECT, capture_output=True, timeout=10)
        LOG.info(f"GIT TAG: {tag}")
        # Auto-push if remote is configured
        result = subprocess.run(["git", "remote", "-v"], cwd=PROJECT, capture_output=True, text=True, timeout=5)
        if "origin" in result.stdout:
            subprocess.run(["git", "push", "--tags", "origin", "main"],
                          cwd=PROJECT, capture_output=True, timeout=30)
            LOG.info("GIT PUSH: pushed to origin")
    except Exception as e:
        LOG.warning(f"Git tag/push failed: {e}")


# === NOTIFICATION (lightweight — write to file, expandable to webhook) ===
def notify(message, level="info"):
    """Append to notification log. Hook in webhook/email/Telegram here later."""
    entry = {"ts": datetime.utcnow().isoformat(), "level": level, "msg": message}
    notif_file = LOGS / "notifications.jsonl"
    with open(notif_file, "a") as f:
        f.write(json.dumps(entry) + "\n")

    # Placeholder for webhook — uncomment and set WEBHOOK_URL env var:
    # webhook = os.getenv("WEBHOOK_URL")
    # if webhook:
    #     try:
    #         requests.post(webhook, json={"text": f"[CA {level.upper()}] {message}"}, timeout=5)
    #     except: pass


# === MAIN SUPERVISOR LOOP ===
SUPERVISOR_START = time.time()

def run_cycle(cycle_num):
    """Execute one full pipeline cycle with self-healing."""
    LOG.info(f"\n{'#'*60}")
    LOG.info(f"CYCLE {cycle_num} STARTING — {datetime.utcnow().isoformat()}")
    LOG.info(f"{'#'*60}")

    cycle_start = datetime.utcnow().isoformat()
    error_db = ErrorDB()
    fixer = AutoFixer(error_db)

    # Import engine phases dynamically (so auto-fixes take effect)
    sys.path.insert(0, str(SRC))
    # Force reimport to pick up any auto-fix patches
    for mod in ["engine", "engine_v2"]:
        if mod in sys.modules:
            del sys.modules[mod]
    try:
        import engine_v2 as eng
    except ImportError:
        try:
            import engine as eng
            LOG.warning("engine_v2 not found — falling back to engine v1")
        except Exception as e:
            LOG.critical(f"Cannot import engine: {e}")
            entry = error_db.record_error("import", str(e), traceback.format_exc())
            fixer.apply_fix(entry)
            notify(f"CRITICAL: engine import failed: {e}", "critical")
            return

    results = {}

    # Define phases with dependencies — v2 pipeline
    phases = [
        ("trade_database",     eng.build_trade_database,                []),
        ("rentec_13f",         eng.parse_rentec_13f,                    []),
        ("member_metadata",    eng.fetch_member_metadata,               []),
        ("cohesion_matrix",    eng.build_cohesion_matrix,               ["trade_database"]),
        ("trade_vectors",      lambda: eng.vectorize_and_beta(eng.TICKERS), []),
        ("vol_targets",        lambda: eng.vol_and_sizing(eng.TICKERS), []),
        ("hmm_regimes",        lambda: eng.hmm_regimes(eng.TICKERS),   []),
        ("options_pricing",    lambda: eng.price_options(eng.TICKERS),  ["vol_targets"]),
        ("cointegration",      lambda: eng.cointegration_scan(eng.TICKERS), []),
        ("legislation",        eng.legislative_crossref,                []),
        ("quant_quake",        eng.verify_quant_quake,                  []),
        ("final_table",        eng.synthesize_final_table,              ["rentec_13f", "hmm_regimes", "options_pricing"]),
    ]

    phase_results = []
    for name, func, deps in phases:
        r = run_phase(name, func, error_db, fixer, depends_on=deps, results=results)
        results[name] = r
        phase_results.append(r)

    # Health report
    health = write_health(phase_results, cycle_num, cycle_start)
    health_pct = health["summary"]["health_pct"]

    # Version tag
    tag_successful_run(cycle_num, health_pct)

    # Notifications
    if health_pct == 100:
        notify(f"Cycle {cycle_num}: ALL PHASES GREEN ({health_pct}%)")
    elif health_pct >= 70:
        failed = [r.name for r in phase_results if r.status == "failed"]
        notify(f"Cycle {cycle_num}: {health_pct}% — failed: {', '.join(failed)}", "warning")
    else:
        failed = [r.name for r in phase_results if r.status == "failed"]
        notify(f"Cycle {cycle_num}: {health_pct}% DEGRADED — failed: {', '.join(failed)}", "error")

    return health


def main():
    LOG.info("=" * 60)
    LOG.info("CONGRESSIONAL ALPHA SUPERVISOR — STARTING")
    LOG.info(f"Project: {PROJECT}")
    LOG.info(f"Cycle interval: {CYCLE_INTERVAL}s")
    LOG.info(f"Max retries per phase: {MAX_RETRIES}")
    LOG.info(f"Max auto-fixes per cycle: {MAX_AUTO_FIXES}")
    LOG.info("=" * 60)

    cycle = 1
    while True:
        try:
            health = run_cycle(cycle)
            cycle += 1
        except KeyboardInterrupt:
            LOG.info("Supervisor stopped by user (Ctrl+C)")
            notify("Supervisor stopped by user", "info")
            break
        except Exception as e:
            LOG.critical(f"Supervisor crash in cycle {cycle}: {e}")
            LOG.critical(traceback.format_exc())
            notify(f"SUPERVISOR CRASH: {e}", "critical")
            time.sleep(60)  # Wait 1 min before retrying after crash

        # Wait for next cycle
        LOG.info(f"Next cycle in {CYCLE_INTERVAL}s ({CYCLE_INTERVAL//60} min)")
        try:
            time.sleep(CYCLE_INTERVAL)
        except KeyboardInterrupt:
            LOG.info("Supervisor stopped during sleep")
            break


if __name__ == "__main__":
    main()
