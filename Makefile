.PHONY: install run daemon start stop restart status check logs clean

# === SETUP ===
install:
	pip3 install -r requirements.txt --break-system-packages
	mkdir -p data/{raw,parsed,cache} output logs
	@echo "Done. Set API keys in .env then: make daemon"

# === RUN MODES ===
run:
	python3 src/engine.py

daemon:
	nohup python3 src/supervisor.py > logs/supervisor_stdout.log 2>&1 &
	@echo "Supervisor PID: $$(pgrep -f supervisor.py)"

# === SYSTEMD (production) ===
start:
	cp congressional-alpha.service /etc/systemd/system/
	systemctl daemon-reload
	systemctl enable congressional-alpha
	systemctl start congressional-alpha
	@echo "Service started. Check: make status"

stop:
	systemctl stop congressional-alpha

restart:
	systemctl restart congressional-alpha

# === MONITORING ===
status:
	@bash check.sh

check:
	@cat output/status.txt 2>/dev/null || echo "No status yet"

logs:
	@tail -50 logs/supervisor_$$(date +%Y%m%d).log 2>/dev/null || echo "No logs today"

errors:
	@python3 -c "import json; db=json.load(open('data/cache/error_db.json')); [print(f\"{e['ts'][:19]} {e['phase']}: {e['error'][:120]}\") for e in db['errors'][-20:]]" 2>/dev/null || echo "No errors yet"

fixes:
	@python3 -c "import json; db=json.load(open('data/cache/error_db.json')); [print(f\"{'✓' if f['success'] else '✗'} {f['ts'][:19]} {f['fix_type']}: {f['description'][:80]}\") for f in db.get('fixes_applied',[])[-20:]]" 2>/dev/null || echo "No fixes yet"

health:
	@python3 -c "import json; h=json.load(open('output/health.json')); print(json.dumps(h['summary'],indent=2))" 2>/dev/null || echo "No health data"

# === INDIVIDUAL PHASES (manual testing) ===
ptr:
	python3 -c "from src.engine import verify_all_congressional_trades; verify_all_congressional_trades()"

rentec:
	python3 -c "from src.engine import parse_rentec_13f; parse_rentec_13f()"

options:
	python3 -c "from src.engine import verify_options_chains; verify_options_chains()"

hmm:
	python3 -c "from src.engine import fit_hmm_regimes, TICKERS; fit_hmm_regimes(TICKERS)"

coint:
	python3 -c "from src.engine import test_cointegration; test_cointegration('VST','NRG')"

quake:
	python3 -c "from src.engine import verify_quant_quake; verify_quant_quake()"

vol:
	python3 -c "from src.engine import calc_vol_targets, TICKERS; calc_vol_targets(TICKERS)"

# === MAINTENANCE ===
clean:
	rm -rf data/raw/* data/cache/* output/* logs/*

clean-errors:
	rm -f data/cache/error_db.json
	@echo "Error database cleared"
