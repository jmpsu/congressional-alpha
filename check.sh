#!/bin/bash
# Usage: bash check.sh
# Shows current status without disrupting the running pipeline
set -e
PROJECT="/root/projects/congressional-alpha"

echo "=== CONGRESSIONAL ALPHA STATUS ==="
echo ""

# One-liner status
if [ -f "$PROJECT/output/status.txt" ]; then
    cat "$PROJECT/output/status.txt"
else
    echo "No status yet — supervisor may not have completed first cycle"
fi
echo ""

# Service status
echo "--- Service ---"
systemctl is-active congressional-alpha 2>/dev/null || echo "not running as service"
echo ""

# Health summary
if [ -f "$PROJECT/output/health.json" ]; then
    echo "--- Health ---"
    python3 -c "
import json
h = json.load(open('$PROJECT/output/health.json'))
s = h['summary']
print(f\"Health: {s['health_pct']}% | OK: {s['succeeded']} | FAIL: {s['failed']} | SKIP: {s['skipped']}\")
print(f\"Uptime: {h['uptime_seconds']//3600:.0f}h {(h['uptime_seconds']%3600)//60:.0f}m\")
print(f\"Auto-fixes this cycle: {h.get('auto_fixes_this_cycle', 0)}\")
print()
for name, p in h['phases'].items():
    icon = '✓' if p['status']=='success' else '✗' if p['status']=='failed' else '○'
    fix = ' [AUTO-FIXED]' if p.get('auto_fixed') else ''
    print(f\"  {icon} {name}: {p['status']} ({p['duration_sec']}s, {p['attempts']} attempts){fix}\")
"
fi
echo ""

# Recent errors
if [ -f "$PROJECT/data/cache/error_db.json" ]; then
    echo "--- Recent Errors (last 5) ---"
    python3 -c "
import json
db = json.load(open('$PROJECT/data/cache/error_db.json'))
for e in db['errors'][-5:]:
    fix = f\" → FIX: {e['fix_applied']}\" if e.get('fix_applied') else ''
    print(f\"  [{e['ts'][:19]}] {e['phase']}: {e['error'][:100]}{fix}\")
"
fi
echo ""

# Recent auto-fixes
if [ -f "$PROJECT/data/cache/error_db.json" ]; then
    echo "--- Recent Auto-Fixes (last 5) ---"
    python3 -c "
import json
db = json.load(open('$PROJECT/data/cache/error_db.json'))
for f in db.get('fixes_applied', [])[-5:]:
    icon = '✓' if f['success'] else '✗'
    print(f\"  {icon} [{f['ts'][:19]}] {f['fix_type']}: {f['description'][:80]}\")
"
fi
echo ""

# GitHub resolver stats
if [ -f "$PROJECT/data/cache/error_db.json" ]; then
    echo "--- GitHub Resolver ---"
    python3 -c "
import json
db = json.load(open('$PROJECT/data/cache/error_db.json'))
learned = [p for p in db.get('known_patterns', []) if p.get('learned_from') == 'github_resolver']
gh_fixes = [f for f in db.get('fixes_applied', []) if 'GitHub' in f.get('description', '') or 'Claude' in f.get('description', '')]
print(f'  Patterns learned from GitHub: {len(learned)}')
print(f'  GitHub-powered fixes attempted: {len(gh_fixes)}')
print(f'  GitHub-powered fixes succeeded: {len([f for f in gh_fixes if f[\"success\"]])}')
" 2>/dev/null
fi
echo ""

# GitHub cache size
if [ -d "$PROJECT/data/cache/github" ]; then
    gh_cached=$(ls "$PROJECT/data/cache/github/"*.json 2>/dev/null | wc -l)
    echo "  Cached GitHub searches: $gh_cached"
fi
echo ""

# Git log
echo "--- Recent Git Activity (last 5) ---"
cd "$PROJECT" && git log --oneline -5 2>/dev/null || echo "No git history"
echo ""

# Output files
echo "--- Output Files ---"
ls -lh "$PROJECT/output/"*.json 2>/dev/null | awk '{print "  "$NF, $5, $6, $7}'
echo ""

# Disk
echo "--- Disk ---"
du -sh "$PROJECT" 2>/dev/null
