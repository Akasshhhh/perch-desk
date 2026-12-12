# STATE.md — Live project state

> Read this first. Update it before finishing any task.
> Legend: `[ ]` todo · `[~]` in progress · `[x]` done with evidence.

## Current Focus

C3 complete and verified. Next: **C4** — execution on testnet/mainnet/paper.

## Next Command

```
/slice C4
```

## Done

- [x] OpenCode workspace: `opencode.jsonc`, 5 subagents, 5 skills, 3 slash commands.
- [x] Shared memory: `AGENTS.md`, `STATE.md`, `docs/CONTRACTS.md`, `docs/TOUR.md` (demo function map).
- [x] Repo scaffold: `backend/`, `frontend/`, `evals/`, `docker-compose.yml`, `Makefile`, `.env.example`, CI.
- [x] Git initialized, initial commit + granular-commit policy.
- [x] **C1 market data** — verified: 30d backfill BTC/ETH/SOL 720 candles + 720 funding each, rerun identical counts, 0 duplicate keys, max gap 1h; `pytest -q` 15 passed; `ruff check .` clean; live as-of-yesterday-12:00UTC query over candles/funding/news leaked 0 rows; WS smoke 9 subscriptions 0 errors; news 30 ingested, rerun 0 new.
- [x] **C2 agent pipeline** — verified offline: `pytest -q` **33 passed** (18 new), ruff clean; fake-provider BTC/ETH/SOL runs all `completed` with intent or no-trade, 14 `agent_outputs` per run with per-stage model/tokens/cost; chop score v1 persisted with components (BTC 100.0 = clamped: funding_z 1.18, 24h range 21.3%, 13 flips/7d); backdated run `--as-of 2026-12-04T12:00Z` correctly stamps runs + chop_scores; budget + repair/retry paths tested. **LIVE free+paid runs pending keys/Ollama — not claimed.**
- [x] **C3 risk gate + kill switch** — verified: `pytest -q` **56 passed** (23 new), ruff clean; e2e fake run → intent → gate verdict pass 12/12 checks → approval `pending`; kill round trip with API **stopped**: engage → intent rejected `kill_switch: engaged for network paper`, no ticket → re-arm → next run passes; `UPDATE`/`DELETE` on `audit_log` raise (append-only trigger, re-proven live); mainnet config stricter on all 7 numeric keys + `locked: true`; operator `edit` to $999,999 re-gates → reject, ticket stays pending.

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
- [x] Free-model full run; schema repair/retry; weak tool calling handled — **live 2026-12-12**: free BTC run completed `no_trade` on 9 stages of `qwen2.5:7b`; paid BTC/ETH/SOL completed `no_trade` on `deepseek/deepseek-v4.1-flash-1017` after strict-schema + error-fed repair fixes (see `docs/TEST-REPORT-2026-12-12.md`)
- [x] Per-run token/cost budget + spend recorded — clean `budget_exceeded` path tested; costs corrected to real OpenRouter rates (a $0.002 run no longer bills $19)
- [x] Test: BTC run on free and paid ends in intent or explicit no-trade — live free and paid BTC runs both ended in explicit `no_trade`; fake-provider intent path still covers the order branch

### C3 — Risk gate and kill switch
- [x] Deterministic gate, zero LLM — `app/risk/gate.py`, 12 checks, no model import anywhere under `app/risk/`
- [x] Per-network limits config (all 9 limits + stop requirement) — `config/risk.{paper,testnet,mainnet}.yaml`; mainnet stricter on every numeric key + `locked: true` (asserted in tests)
- [x] Append-only audit log with reasons — `gate_verdicts` + `audit_log` trigger-enforced; UPDATE/DELETE raise (verified live)
- [x] Approval default + auto opt-in — `mode: approval` everywhere; auto skips the ticket, still gated + audited
- [~] Kill switch: cancel orders, optional flatten, block new, re-arm; UI/chat/CLI — blocking + re-arm + CLI (API-down) proven; **cancel/flatten act on C4's execution layer** (flag recorded now); UI=C5, chat=C6
- [x] Unit test per limit rejects — 23 tests, one per check with its reason
- [x] Test: no agent/chat output can break a limit — operator `edit` to $999,999 re-gates → reject; `gate()` has no limits parameter (asserted)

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
9. Daily-loss check counts unrealized PnL only until C4 fills exist — extension point is check 8 in `app/risk/gate.py`.
10. Append-only live enforcement is the DB trigger; `REVOKE UPDATE/DELETE` from a dedicated app role is deferred to the production role split (the single `desk` role also owns DDL) — noted in `schema.sql`.
11. Kill switch records the `flatten` flag now; C4's execution layer acts on it and cancels open orders.
12. `POST /api/kill-switch`, `POST /api/approvals/{id}/decide`, `GET /api/audit` are unauthenticated until the C5 operator session lands (flagged in code comments).
13. `positions` table added in C3 (gate reads it for caps); C4 fills it from venue state.
14. **Chop v1 saturates at 100** (range term dominates; OI change is 0 because OI history is not backfilled) — every live run says `no_trade`. Fix chop v2 + backfill OI before relying on live intents for the demo. Details: `docs/TEST-REPORT-2026-12-12.md` F8.
15. Gate freshness reads mark/ctx snapshots; hour-truncated `as_of` can hide intra-hour marks (F7). Run the live WS feed (or align marks) for gate-passing demo runs.
16. Testnet account balance is 0.0 — fund via faucet before C4 order tests. No testnet order has been placed.
17. Test-discovered fixes landed: `.env` loading, `--profile paid` resolution, 300s LLM timeout, typed run errors, real OpenRouter costs, strict JSON schemas, error-fed repair. See the test report.

## Decisions This Session

- Architect = `opencode-go/kimi-k3.1-pro`; workhorse = `opencode-go/glm-5.3`; fast = `opencode-go/deepseek-v4.1-flash`; micro = `opencode-go/mimo-v2.6-flash`; fallback = `opencode-go/iceman-contributor-free`.
- Default model is workhorse; `plan` is architect; subagents pin their own tier.
- Market data is read from mainnet public endpoints in every mode; gate price checks use the order's target network.
- C1: schema applied idempotently from `schema.sql` at startup (no alembic for this sprint); venue client injectable transport + recorded JSON fixtures so tests never hit the network; backfill window anchored to the current hour so reruns cover the same window.
- C2: one OpenAI-compatible adapter serves both profiles; `config/models.yaml` holds env-var names, never keys; paid default is a cheap hosted model (user overrides via `PAID_LLM_*`); pipeline verified offline with FakeProvider because this machine has no live LLM — live runs recorded when keys arrive.
- C2: intent stored as `agent_outputs(stage='intent')` + `decisions.intent_id` pointer (CONTRACTS has no intents table); budget charges persist after stage rows so a sibling budget raise can't cancel a finished stage.
- C3: gate reads the intent from the `agent_outputs(stage='intent')` row (watch-list #7 honored, no new table); append-only enforced by a PL/pgSQL trigger on `gate_verdicts` + `audit_log`; the kill CLI requires `--reason` on both engage and re-arm so every transition is audited; limits come only from `config/risk.<network>.yaml` — `gate()` takes no limits argument, asserted in tests; gate runs only from the pipeline runner after the PM, never from an agent stage.

## Files Touched This Session

C3: `config/risk.{paper,testnet,mainnet}.yaml`, `backend/app/risk/{audit,limits,gate,kill,approvals}.py`, `backend/app/contracts.py` (+GateCheck/GateVerdict), `backend/app/schema.sql` (+gate_verdicts/audit_log/kill_switch/approvals/positions, append-only triggers), `backend/app/agents/{runner,run}.py` (gate after PM), `backend/app/api.py` (kill/approvals/audit routes), `backend/tests/test_risk.py`, `docs/TOUR.md`.
