.PHONY: up down logs test eval backfill kill fmt lint

# Override for a venv: `make eval PY=backend/.venv/bin/python`
PY ?= python

up:
	docker compose up --build

down:
	docker compose down

logs:
	docker compose logs -f api web

test:
	cd backend && $(PY) -m pytest -q
	cd frontend && npm test -- --runInBand

eval:
	$(PY) -m evals.run --profile free
	$(PY) -m evals.run --profile paid

backfill:
	cd backend && python -m app.backfill --days 30 --symbols BTC,ETH,SOL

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
	cd backend && python -m app.risk.kill --engage --apply --reason "operator halt"

reconcile:
	cd backend && python -m app.exec.reconcile   # --network testnet to target one

fmt:
	cd backend && ruff format .
	cd frontend && npm run format

lint:
	cd backend && ruff check .
	cd frontend && npm run lint
