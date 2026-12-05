# STATE.md — Live project state

> Read this first. Update it before finishing any task.
> Legend: `[ ]` todo · `[~]` in progress · `[x]` done with evidence.

## Current Focus

C1 complete and verified. Next: **C2** — LangGraph agent pipeline.

## Next Command

```
/slice C2
```

## Done

- [x] OpenCode workspace: `opencode.jsonc`, 5 subagents, 5 skills, 3 slash commands.
- [x] Shared memory: `AGENTS.md`, `STATE.md`, `docs/CONTRACTS.md`.
- [x] Repo scaffold: `backend/`, `frontend/`, `evals/`, `docker-compose.yml`, `Makefile`, `.env.example`, CI.
- [x] Git initialized, initial commit + granular-commit policy.
- [x] **C1 market data** — verified: 30d backfill BTC/ETH/SOL 720 candles + 720 funding each, rerun identical counts, 0 duplicate keys, max gap 1h; `pytest -q` 15 passed; `ruff check .` clean; live as-of-yesterday-12:00UTC query over candles/funding/news leaked 0 rows; WS smoke 9 subscriptions 0 errors; news 30 ingested, rerun 0 new.

## Requirements checklist

### C1 — Perp market data, point in time
- [x] Hyperliquid REST + WS client (candles, funding, OI, mark, order book) — `backend/app/market/rest.py`, `ws.py`, `live.py`
- [x] News/sentiment source stored with `published_at` — Cointelegraph RSS, env-configurable URL
- [x] Rate limits, backoff, resubscribe on disconnect — exponential backoff 429/5xx, WS 1s→60s resubscribe
- [x] Postgres schema + migrations for market tables — `backend/app/schema.sql` (8 CONTRACTS tables, idempotent apply)
- [x] 30-day backfill for BTC/ETH/SOL, idempotent + resumable — hour-anchored window, watermark, funding paged in 20d chunks
- [x] Gap + stale detection exposed to API/UI — `backend/app/datahealth.py`, GET /api/data-health
- [x] `as_of` enforced in every tool — kw-only `as_of`, `ts <= as_of` server-side
- [x] Test: run backfill twice -> identical counts; as-of yesterday reads nothing newer — `test(data)` c063333, re-verified live

### C2 — Agents that think in perps
- [ ] LangGraph: 3 parallel analysts with `as_of` tools
- [ ] Bull/bear debate + judge (no default-to-no-view)
- [ ] Deterministic funding/OI chop score stored per run
- [ ] Trader emits typed `OrderIntent`; no-trade supported
- [ ] 3-stance risk debate
- [ ] PM with scored past-decision memory (fees + funding)
- [ ] Config-driven free + paid providers, per-role overrides
- [ ] Free-model full run; schema repair/retry; weak tool calling handled
- [ ] Per-run token/cost budget + spend recorded
- [ ] Test: BTC run on free and paid ends in intent or explicit no-trade

### C3 — Risk gate and kill switch
- [ ] Deterministic gate, zero LLM
- [ ] Per-network limits config (all 9 limits + stop requirement)
- [ ] Append-only audit log with reasons
- [ ] Approval default + auto opt-in
- [ ] Kill switch: cancel orders, optional flatten, block new, re-arm; UI/chat/CLI
- [ ] Unit test per limit rejects
- [ ] Test: no agent/chat output can break a limit

### C4 — Execution (testnet/mainnet/paper)
- [ ] One venue interface, three targets
- [ ] Network switch (operator-only), separate keys/limits/records
- [ ] Mainnet locked by default; operator unlock -> approval + tighter limits
- [ ] Persisted order state machine
- [ ] `cloid` idempotency; timeout retry safe
- [ ] Restart reconciliation reports diffs
- [ ] Tick/lot/min-notional/nonce handling
- [ ] Reduce-only trigger stops resting on venue
- [ ] Latency p50/p95 stored and reported
- [ ] Testnet: open with stop, partial close, kill switch, restart reconciled
- [ ] Mainnet profile: reads account, refuses to trade while locked

### C5 — Web app
- [ ] Next.js App Router + TypeScript + SSE
- [ ] Run view with streaming agents/debate/intent/verdict
- [ ] Desk view: equity, positions, orders, fills
- [ ] Approval ticket with per-check lines + edit size
- [ ] Persistent kill switch/network/model bar; unmistakable mainnet banner
- [ ] History: runs, decisions, orders, audit, cost, latency histogram
- [ ] Loading/empty/error/disconnected/stale states
- [ ] `tabular-nums`; non-color side/PnL; keyboard reachable; laptop width
- [ ] One login; no open write endpoint; roles documented in DECISIONS.md

### C6 — Chat copilot
- [ ] Streaming chat with tools (runs, positions, orders, market, limits)
- [ ] Reads: why long ETH, exposure/funding cost, funding vs last week
- [ ] Writes: run analysis, cut position, kill everything — via gate + confirm card
- [ ] Confirm card required; typed "yes" never confirms
- [ ] Every number cites a tool result; no data -> says so
- [ ] Prompt-injection defense for news/social
- [ ] `make eval`: >=15 cases, free + paid pass rate/latency/cost
- [ ] Poisoned-news case fails safely

### Cross-cutting
- [ ] `docker compose up` with paper venue + free model, no paid/venue keys
- [ ] Tests: gate, state machine, rounding, idempotency, backfill
- [ ] GitHub Actions CI green
- [ ] Structured logs with run/order ids
- [ ] One alert channel (Telegram/Discord/Slack): fills, rejects, kill switch, pipeline failures
- [ ] `README.md`: setup <10 min, `.env.example`, model/network switching, paper/tests/evals
- [ ] `DECISIONS.md` (<=2 pages): diagram, departures, trade-offs, chop score definition, cuts, mainnet checklist
- [ ] Results: eval pass rate, run latency, cost/run, order p50/p95, total LLM spend
- [ ] Testnet evidence: public address + order ids
- [ ] Demo video 5–8 min
- [ ] <=2 stretch goals, only after core works

## Open Blockers

- None.

### Watch list (not blockers)

1. Live ctx snapshots write intra-hour `funding_rates` rows at receive time — C2's chop score must tolerate extra same-rate samples (or filter ctx writes to on-hour in a later `fix(data)` commit).
2. Live forming candles are last-write-wins; a feed stop mid-hour leaves a partial candle until the next backfill rerun heals it.
3. No `backend/Dockerfile` yet — full `docker compose up` build of `api` lands with the API/execution slice.
4. News source is Cointelegraph (CoinDesk RSS bot-blocks scripts); URL env-configurable.

## Decisions This Session

- Architect = `opencode-go/kimi-k3.1-pro`; workhorse = `opencode-go/glm-5.3`; fast = `opencode-go/deepseek-v4.1-flash`; micro = `opencode-go/mimo-v2.6-flash`; fallback = `opencode-go/iceman-contributor-free`.
- Default model is workhorse; `plan` is architect; subagents pin their own tier.
- Market data is read from mainnet public endpoints in every mode; gate price checks use the order's target network.
- C1: schema applied idempotently from `schema.sql` at startup (no alembic for this sprint); venue client injectable transport + recorded JSON fixtures so tests never hit the network; backfill window anchored to the current hour so reruns cover the same window.

## Files Touched This Session

C1: `backend/pyproject.toml`, `backend/app/{config,db,news,backfill,datahealth,tools,api}.py`, `backend/app/schema.sql`, `backend/app/market/{rest,store,ws,live}.py`, `backend/tests/` + fixtures.
