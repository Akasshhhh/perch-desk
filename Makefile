.PHONY: up down logs test eval backfill kill fmt lint testnet-data

# Override for a venv: `make eval PY=backend/.venv/bin/python`
PY ?= backend/.venv/bin/python
BPY ?= .venv/bin/python

up:
	docker compose up --build

down:
	docker compose down

logs:
	docker compose logs -f api web

test:
	cd backend && $(BPY) -m pytest -q
	cd frontend && npm test -- --runInBand

eval:
	$(PY) -m evals.run --profile free
	$(PY) -m evals.run --profile paid

backfill:
	cd backend && $(BPY) -m app.backfill --days 30 --symbols BTC,ETH,SOL

# Fresh-clone demo prep: history + news + health, inside the api container.
demo-data:
	docker compose exec api python -m app.backfill --days 30 --symbols BTC,ETH,SOL
	docker compose exec api python -m app.news
	docker compose exec api python -m app.datahealth

# Snapshot the TESTNET network's own public marks into `network_marks` (no keys).
# The gate's price band, stop side and freshness for a testnet order read this, not
# the mainnet mark. Run before a testnet run; `run_one` also snapshots at run start.
testnet-data:
	cd backend && $(BPY) -m app.market.network_marks --network testnet --symbols BTC,ETH,SOL

# Operator kill from the CLI. `OPERATOR_PASSWORD` is REQUIRED when the API has one
# configured: without the header the route answers 401 and `-f` makes this fail, by
# design. The kill also works with the API down — `kill-hard` below needs no header.
kill:
	curl -fsS -X POST http://localhost:8000/api/kill-switch \
		-H 'content-type: application/json' \
		-H "x-operator-password: $$OPERATOR_PASSWORD" \
		-d '{"engage":true,"flatten":false,"reason":"cli"}'

# Operator-only: also cancel open orders on the venue (paper: local state).
kill-hard:
	cd backend && $(BPY) -m app.risk.kill --engage --apply --reason "operator halt"

reconcile:
	cd backend && $(BPY) -m app.exec.reconcile   # --network testnet to target one

fmt:
	cd backend && ruff format .
	cd frontend && npm run format

lint:
	cd backend && ruff check .
	cd frontend && npm run lint
