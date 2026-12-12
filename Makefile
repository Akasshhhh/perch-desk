.PHONY: up down logs test eval backfill kill fmt lint

up:
	docker compose up --build

down:
	docker compose down

logs:
	docker compose logs -f api web

test:
	cd backend && pytest -q
	cd frontend && npm test -- --runInBand

eval:
	cd evals && python -m evals.run --profile free
	cd evals && python -m evals.run --profile paid

backfill:
	cd backend && python -m app.backfill --days 30 --symbols BTC,ETH,SOL

kill:
	curl -fsS -X POST http://localhost:8000/api/kill-switch \
		-H 'content-type: application/json' \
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
