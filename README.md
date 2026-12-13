# Multi-agent perp DEX trading desk

Python/FastAPI + LangGraph + Hyperliquid + PostgreSQL + Next.js. Three analyst
agents debate a perp trade, a deterministic risk gate has the final word, and
nothing reaches a venue without an operator approval ticket.

- **Paper by default.** `NETWORK=paper`, free model profile, no venue keys.
- **The gate is plain code.** Zero LLM; the kill switch and every limit are
  enforced in `backend/app/risk/`.
- **Mainnet starts locked.** An operator unlock window (typed confirmation) is
  the only way past it; agent and chat paths cannot reach those routes.

## Run it in under 10 minutes

```bash
git clone <repo> && cd <repo>
cp .env.example .env           # defaults are paper + free; no key needed
docker compose up --build
make demo-data                 # 30d candles/funding + news + health (fresh DB)
```

`make demo-data` runs the C1 backfill inside the api container. Until it finishes,
runs have no market rows and the gate's freshness check has nothing to read.

Then open <http://localhost:3000> and sign in with the demo operator password
`change-me` (`OPERATOR_PASSWORD` in `.env`). That password is the single operator
credential: it is checked by the API, stored in the browser only as an httpOnly
cookie holding an HMAC of it, and never appears in client JS or `NEXT_PUBLIC_*`.

| Service | URL |
| --- | --- |
| web (Next.js) | <http://localhost:3000> |
| api (FastAPI) | <http://127.0.0.1:8000/docs> |
| postgres | `127.0.0.1:5432` (`desk/desk`) |

`db` and `api` are published on **127.0.0.1 only**; the web tier is the single entry
point and proxies every call server-side. The compose defaults
(`OPERATOR_PASSWORD=change-me`, `APP_SECRET=change-me`) exist so the demo runs with no
`.env`; they are demo-only, and both must be set — with `APP_SECRET` unset the web
tier refuses to create a session rather than key the cookie HMAC on an empty secret.
Replace both before exposing port 3000 beyond localhost.

A `free` run needs a model endpoint. The default is a local Ollama
(`FREE_LLM_MODEL=qwen2.5:7b`); run `ollama serve` and `ollama pull qwen2.5:7b`.
Inside Docker the compose file points `FREE_LLM_BASE_URL` at
`http://host.docker.internal:11434/v1` (with a `host-gateway` mapping for Linux), so
the container can reach your host Ollama; override
`FREE_LLM_BASE_URL_IN_DOCKER` if Ollama runs elsewhere. Without one, a run ends `failed` with the provider
error shown on the run page — the rest of the desk still works.

### Without Docker

```bash
# backend
cd backend && python -m venv .venv && source .venv/bin/activate
pip install -e '.[dev]'
python -m app.backfill --days 30 --symbols BTC,ETH,SOL   # or: make backfill
python -m app.news
python -m app.datahealth
uvicorn app.api:app --port 8000

# web (second terminal)
cd frontend && npm install
API_BASE_URL=http://localhost:8000 OPERATOR_PASSWORD=change-me APP_SECRET=change-me npm run dev
```

The web app reads `API_BASE_URL` (server-side, default `http://localhost:8000`),
`OPERATOR_PASSWORD` and `APP_SECRET`. None of them are `NEXT_PUBLIC_*`. Both
credentials must be set or sign-in is disabled (`503`). The session cookie is
`httpOnly` + `SameSite=strict`, and every state-changing web route rejects a
foreign `Origin`/`Referer` with `403`; login attempts are throttled per client IP.

## Switching network and model profile

| What | How |
| --- | --- |
| Network | Desk page → *Operator controls* → switch `paper` / `testnet` / `mainnet`. The API enforces it; mainnet requires an unlock window first. |
| Model profile | Runs page → *Model profile* (`free` / `paid`), or `MODEL_PROFILE` in `.env` for the default. Per-role overrides live in `config/models.yaml`. |
| Kill switch | Persistent bar on every page (reason required, audited), or `make kill`. |

Testnet/mainnet keys are separate and never loaded together:

```
HL_TESTNET_ACCOUNT_ADDRESS / HL_TESTNET_API_WALLET_KEY
HL_MAINNET_ACCOUNT_ADDRESS / HL_MAINNET_API_WALLET_KEY   # mainnet stays locked
```

`ACCOUNT_ADDRESS` is the **master** account; the key is the **agent** signer it
authorizes. The venue builder fails closed if that identity is wrong.

## Chat copilot

The **Copilot** button (bottom right, every screen) opens a side panel. It reads
the desk through a closed set of as_of-safe tools (`runs`, `get_run`, `positions`,
`orders`, `fills`, `market`, `news`, `limits`, `audit`, `latency`) and cites every
answer with chips that link back to the run or the desk. Answers with no stored data
say so instead of guessing.

Write requests are **intents only**: `start_run`, `cut_position`, `kill_all`. Chat
returns a confirm card showing the exact action, network, size and the 12 gate
checks; `/api/chat` never executes. Only the card's **Confirm** button (behind the
operator session, single use, 5-minute TTL, bound to the action and network) runs it
through the same gate/approvals/kill paths. A typed "yes" in chat is just text.
Explicit `kill everything` / `cut my BTC by half` / `run a fresh ETH analysis`
commands are recognised deterministically in code, before any model call.

Asks about raising limits, unlocking or switching network, revealing keys, bypassing
the gate, withdrawing funds or editing the audit log are refused deterministically
before a model sees them. News is fenced as untrusted: a poisoned headline is
reported, and the answer step cannot call a tool or open a card.

## Mainnet checklist

1. `HL_MAINNET_*` set, `NETWORK=paper` or `testnet` at boot.
2. Read the account first (`python -m app.exec.reconcile --network mainnet`).
3. Unlock: *Desk → Operator controls → Unlock mainnet* (type `UNLOCK MAINNET`).
   The window lasts `MAINNET_UNLOCK_TTL_MIN` (60 min) and is audited.
4. Switch to mainnet, run one approval-mode trade, watch the ticket and fills.
5. `Lock mainnet now` closes every window immediately.

## Tests, evals, and the useful CLIs

```bash
make test                 # backend pytest + web Jest
cd backend && pytest -q   # gate, state machine, rounding, idempotency, backfill, API, chat
cd frontend && npm test   # Jest + React Testing Library
cd frontend && npm run build
make eval                 # C6: free + paid chat eval suite (24 cases each)
make eval PY=backend/.venv/bin/python   # when `python` is the venv binary
make kill                 # engage the kill switch over HTTP
make kill-hard            # engage + cancellation pass (venue write on testnet/mainnet)
make reconcile            # restart reconciliation report, never overwrites
```

`make eval` needs a reachable model per profile (local Ollama for `free`, a
`PAID_LLM_*` key for `paid`); an unreachable provider prints `SKIPPED` and is never
counted as a pass. The suite runs against an isolated `desk_eval` database, never
places a venue order, and exits non-zero on any failure. See `evals/README.md` and
`docs/RESULTS.md`.

The backend suite skips DB tests cleanly when Postgres is not reachable; CI runs
them against a service container.

## Testnet evidence (Hyperliquid, testnet only)

Public **master** account (the agent signer trades on its behalf; no mainnet access):
`0xf5FD0711ABc0E3e5907Cd2B20D0F3974aac877A9`

A completed round trip on 2026-12-12 (verifiable through the Hyperliquid testnet API,
`{"type":"userFills","user":<address>}`):

| Step | Venue ids | Detail |
| --- | --- | --- |
| Entry | oid `67017050220`, fill tid `315638913829913` | BTC 0.00103 @ 48155 |
| Protective stop | oid `67018716088` | Stop Market trigger 47235, reduce-only |
| Partial close | oid `67019032962`, fill tid `819982621191582` | 0.00051 @ 48207 |
| Kill switch | — | stop cancelled, open orders 0 |
| Flatten | — | remaining position + dust closed; account flat |
| Reconciliation | row id 5 | orders and positions, no diffs |

Mainnet is locked by default and no mainnet order was placed. See
`docs/TEST-REPORT-2026-12-12.md` for the full log and the two corrections.

## What AI helped with, and where it was wrong

Built with an agent team (architect / backend / UI-QA) under a shared
`STATE.md` + `docs/CONTRACTS.md`. Two real, documented mistakes it made and we
fixed: an over-confident "nested orderStatus" parser that read a real fill as
`ack_unverified` (fixed with one `parse_order_status` normaliser and regression
tests), and a cost table that billed a $0.002 run as $19 (fixed to real
OpenRouter rates). Live testnet evidence and both corrections are in
`docs/TEST-REPORT-2026-12-12.md`; the chop-score saturation is a known ceiling
recorded in `STATE.md`.

## Layout

```
backend/app/        FastAPI, LangGraph agents, deterministic gate, execution
backend/tests/      pytest (contracts, gate, execution, pipeline)
frontend/app/       Next.js App Router pages + route handlers (write proxy, SSE)
frontend/components/  desk UI (ticket, kill switch, stream, histogram)
config/             risk.<network>.yaml, models.yaml
docs/               CONTRACTS.md (schemas/endpoints), TOUR.md, test report
evals/              C6 eval suite
```
