# STATE.md — Live project state

> Read this first. Update it before finishing any task.
> Legend: `[ ]` todo · `[~]` in progress · `[x]` done with evidence.

## Current Focus

C2 complete and verified (offline). Next: **C3** — deterministic risk gate + kill switch.

## Next Command

```
/slice C3
```

## Done

- [x] OpenCode workspace: `opencode.jsonc`, 5 subagents, 5 skills, 3 slash commands.
- [x] Shared memory: `AGENTS.md`, `STATE.md`, `docs/CONTRACTS.md`, `docs/TOUR.md` (demo function map).
- [x] Repo scaffold: `backend/`, `frontend/`, `evals/`, `docker-compose.yml`, `Makefile`, `.env.example`, CI.
- [x] Git initialized, initial commit + granular-commit policy.
- [x] **C1 market data** — verified: 30d backfill BTC/ETH/SOL 720 candles + 720 funding each, rerun identical counts, 0 duplicate keys, max gap 1h; `pytest -q` 15 passed; `ruff check .` clean; live as-of-yesterday-12:00UTC query over candles/funding/news leaked 0 rows; WS smoke 9 subscriptions 0 errors; news 30 ingested, rerun 0 new.
- [x] **C2 agent pipeline** — verified offline: `pytest -q` **33 passed** (18 new), ruff clean; fake-provider BTC/ETH/SOL runs all `completed` with intent or no-trade, 14 `agent_outputs` per run with per-stage model/tokens/cost; chop score v1 persisted with components (BTC 100.0 = clamped: funding_z 1.18, 24h range 21.3%, 13 flips/7d); backdated run `--as-of 2026-12-04T12:00Z` correctly stamps runs + chop_scores; budget + repair/retry paths tested. **LIVE free+paid runs pending keys/Ollama — not claimed.**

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
- [x] LangGraph: 3 parallel analysts with `as_of` tools — `33b80b3`; 14 outputs/run (3 analysts ‖, 4 debate turns, judge, trader+intent, 3 risk stances ‖, PM)
- [x] Bull/bear debate + judge (no default-to-no-view) — judge must pick a side or emit explicit no-view with reasons
- [x] Deterministic funding/OI chop score stored per run — `ddb38d8`; pure Python, `formula_version v1`, components jsonb, intra-hour funding dedupe
- [x] Trader emits typed `OrderIntent`; no-trade supported — `app/contracts.py` matches CONTRACTS field-for-field
- [x] 3-stance risk debate — aggressive/neutral/conservative persisted per run
- [x] PM with scored past-decision memory (fees + funding) — `940b3a9` + `pm_memory` view
- [x] Config-driven free + paid providers, per-role overrides — `config/models.yaml`, env-indirect keys only
- [~] Free-model full run; schema repair/retry; weak tool calling handled — mechanism proven offline (FakeProvider weak-JSON mode + `httpx.MockTransport`, 33 tests); **live free+paid runs pending FREE_LLM/PAID_LLM keys or Ollama**
- [x] Per-run token/cost budget + spend recorded — clean `budget_exceeded` path tested; `runs.tokens_in/out`, `cost_usd` populated
- [~] Test: BTC run on free and paid ends in intent or explicit no-trade — fake-provider runs pass; live-tier runs pending keys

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
5. Chop score v1 saturates at 100 on this week's real data (24h range 21% dominates) — pinned formula, rebalance weights only as v2; note in DECISIONS.md at results time.
6. `pm_memory` view is `LIMIT 50` (PM reads 10 per symbol) — ceiling documented in schema comment.
7. No `intents` table in CONTRACTS: full `OrderIntent` persists as an `agent_outputs` row (`stage='intent'`); the C3 gate must read the intent from there.
8. `POST /api/runs` + SSE stream endpoints are C5 integration work — CLI is the only pipeline entrypoint so far.

## Decisions This Session

- Architect = `opencode-go/kimi-k3.1-pro`; workhorse = `opencode-go/glm-5.3`; fast = `opencode-go/deepseek-v4.1-flash`; micro = `opencode-go/mimo-v2.6-flash`; fallback = `opencode-go/iceman-contributor-free`.
- Default model is workhorse; `plan` is architect; subagents pin their own tier.
- Market data is read from mainnet public endpoints in every mode; gate price checks use the order's target network.
- C1: schema applied idempotently from `schema.sql` at startup (no alembic for this sprint); venue client injectable transport + recorded JSON fixtures so tests never hit the network; backfill window anchored to the current hour so reruns cover the same window.
- C2: one OpenAI-compatible adapter serves both profiles; `config/models.yaml` holds env-var names, never keys; paid default is a cheap hosted model (user overrides via `PAID_LLM_*`); pipeline verified offline with FakeProvider because this machine has no live LLM — live runs recorded when keys arrive.
- C2: intent stored as `agent_outputs(stage='intent')` + `decisions.intent_id` pointer (CONTRACTS has no intents table); budget charges persist after stage rows so a sibling budget raise can't cancel a finished stage.

## Files Touched This Session

C2: `backend/app/contracts.py`, `backend/app/agents/{chopscore,providers,prompts,persist,graph,runner,run,scoring}.py`, `config/models.yaml`, `backend/app/schema.sql` (+runs/agent_outputs/chop_scores/decisions/pm_memory), `backend/app/config.py`, `backend/tests/{test_chopscore,test_pipeline,test_providers}.py`, `docs/TOUR.md`.
