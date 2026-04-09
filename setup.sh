#!/bin/bash
# Run this on your VPS: bash setup.sh
set -e

echo "=== Congressional Alpha — VPS Setup ==="

# [1] Project structure
PROJECT="/root/projects/congressional-alpha"
mkdir -p $PROJECT/{src,data/{raw,parsed,cache},output,logs,tests}
touch $PROJECT/data/{raw,parsed,cache}/.gitkeep $PROJECT/output/.gitkeep

# [2] Python deps
cd $PROJECT
pip3 install -r requirements.txt --break-system-packages

# [3] Environment
if [ ! -f .env ]; then
cat > .env << 'ENV'
CONGRESS_API_KEY=       # Get free key: api.congress.gov/sign-up
FRED_API_KEY=           # Get free key: fred.stlouisfed.org/docs/api/api_key.html
CA_DATA=/root/projects/congressional-alpha/data
CA_PROJECT=/root/projects/congressional-alpha
# WEBHOOK_URL=          # Optional: Slack/Discord/Telegram webhook for alerts
ENV
echo ">>> Edit .env with your API keys: nano $PROJECT/.env"
fi

# [4] Git init
if [ ! -d ".git" ]; then
    git init
    git add -A
    git commit -m "init: congressional alpha engine + self-healing supervisor"
    echo ""
    echo ">>> To connect to GitHub:"
    echo ">>>   1. ssh-keygen -t ed25519 -f ~/.ssh/github -N ''"
    echo ">>>   2. Add ~/.ssh/github.pub to github.com/settings/keys"
    echo ">>>   3. git remote add origin git@github.com:YOUR_USER/congressional-alpha.git"
    echo ">>>   4. git push -u origin main"
fi

# [5] Install systemd service
echo ""
echo ">>> Installing systemd service..."
cp congressional-alpha.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable congressional-alpha
echo ">>> Service installed. Start with: make start"

# [6] Convenience aliases
if ! grep -q "ca-status" /root/.bashrc 2>/dev/null; then
cat >> /root/.bashrc << 'ALIASES'

# Congressional Alpha shortcuts
alias ca="cd /root/projects/congressional-alpha"
alias ca-status="bash /root/projects/congressional-alpha/check.sh"
alias ca-logs="tail -f /root/projects/congressional-alpha/logs/supervisor_$(date +%Y%m%d).log"
alias ca-errors="cd /root/projects/congressional-alpha && make errors"
alias ca-fixes="cd /root/projects/congressional-alpha && make fixes"
ALIASES
echo ">>> Aliases added: ca, ca-status, ca-logs, ca-errors, ca-fixes"
fi

echo ""
echo "=== Setup complete ==="
echo "1. Edit .env with API keys:  nano $PROJECT/.env"
echo "2. Start daemon:             make start"
echo "3. Check status:             make status  (or: ca-status)"
echo "4. View live logs:           make logs    (or: ca-logs)"
