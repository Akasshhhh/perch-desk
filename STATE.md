# STATE.md — Live project state

> Read this first. Update it before finishing any task.
> Legend: `[ ]` todo · `[~]` in progress · `[x]` done with evidence.

## Current Focus

Workspace configured. Next: **C1** — market data + 30-day idempotent backfill.

## Next Command

```
/slice C1
```

## Done

- [x] OpenCode workspace: `opencode.jsonc`, 5 subagents, 5 skills, 3 slash commands.
- [x] Shared memory: `AGENTS.md`, `STATE.md`, `docs/CONTRACTS.md`.
- [x] Repo scaffold: `backend/`, `frontend/`, `evals/`, `docker-compose.yml`, `Makefile`, `.env.example`, CI.
- [x] Git initialized, initial commit.

## Requirements checklist

### C1 — Perp market data, point in time
- [ ] Hyperliquid REST + WS client (candles, funding, OI, mark, order book)
- [ ] News/sentiment source stored with `published_at`
- [ ] Rate limits, backoff, resubscribe on disconnect
- [ ] Postgres schema + migrations for market tables
- [ ] 30-day backfill for BTC/ETH/SOL, idempotent + resumable
- [ ] Gap + stale detection exposed to API/UI
- [ ] `as_of` enforced in every tool
- [ ] Test: run backfill twice -> identical counts; as-of yesterday reads nothing newer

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

## Decisions This Session

- Architect = `opencode-go/kimi-k3.1-pro`; workhorse = `opencode-go/glm-5.3`; fast = `opencode-go/deepseek-v4.1-flash`; micro = `opencode-go/mimo-v2.6-flash`; fallback = `opencode-go/iceman-contributor-free`.
- Default model is workhorse; `plan` is architect; subagents pin their own tier.
- Market data is read from mainnet public endpoints in every mode; gate price checks use the order's target network.

## Files Touched This Session

`opencode.jsonc`, `.opencode/agents/*`, `.opencode/skills/*`, `AGENTS.md`, `STATE.md`, `docs/CONTRACTS.md`, scaffold + CI.
