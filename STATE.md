# STATE.md — Live project state

> Read this first. Update it before finishing any task.
> Legend: `[ ]` todo · `[~]` in progress · `[x]` done with evidence.

## Current Focus

**Submission complete** (302 backend / 40 frontend tests; CI green on `72e41e2`). `master` + `v0.1.1` pushed. **2026-12-24:** demo video rewritten/re-cut to **4:27** (hard limit ≤5 min) with **ElevenLabs `eleven-v4` voice `eric`** via OpenRouter, **no captions**, loudness-normalized −16 LUFS, trimmed idle streaming/static holds, and a clearer standalone script. `docs/demo.mp4` 1280×720 H.264/AAC stereo, compressed to 8.9 MB; GitHub blob view still refuses MP4 previews, so README embeds the GitHub user-attachment player URL (`https://github.com/user-attachments/assets/63f56214-af53-4dfb-adb0-516c3e4ffea3`). Narration cue files are local-only and gitignored. Next: review/approve or per-number citations / live alert channel.

## Next Command

```
open docs/demo.mp4
```

## Done

- [x] OpenCode workspace: `opencode.jsonc`, 5 subagents, 5 skills, 3 slash commands.
- [x] Shared memory: `AGENTS.md`, `STATE.md`, `docs/CONTRACTS.md`, `docs/TOUR.md` (demo function map).
- [x] Repo scaffold: `backend/`, `frontend/`, `evals/`, `docker-compose.yml`, `Makefile`, `.env.example`, CI.
- [x] Git initialized, initial commit + granular-commit policy.
- [x] **C1 market data** — verified: 30d backfill BTC/ETH/SOL 720 candles + 720 funding each, rerun identical counts, 0 duplicate keys, max gap 1h; `pytest -q` 15 passed; `ruff check .` clean; live as-of-yesterday-12:00UTC query over candles/funding/news leaked 0 rows; WS smoke 9 subscriptions 0 errors; news 30 ingested, rerun 0 new.
- [x] **C2 agent pipeline** — verified offline and live: `pytest -q` (pipeline suite) green; fake-provider BTC/ETH/SOL runs with 14 `agent_outputs` per run (per-stage model/tokens/cost). **Live 2026-12-12**: free BTC on `qwen2.5:7b` and paid BTC/ETH/SOL on `deepseek-v4.1-flash-1017` completed end-to-end (explicit `no_trade`; $0.0031–0.0039/paid run after cost correction). Chop v2 (term-clipped) replaced the saturated v1; `as_of` defaults to now for live runs. See `docs/TEST-REPORT-2026-12-12.md`.
- [x] **C3 risk gate + kill switch** — verified: `pytest -q` **56 passed** (23 new), ruff clean; e2e fake run → intent → gate verdict pass 12/12 checks → approval `pending`; kill round trip with API **stopped**: engage → intent rejected `kill_switch: engaged for network paper`, no ticket → re-arm → next run passes; `UPDATE`/`DELETE` on `audit_log` raise (append-only trigger, re-proven live); mainnet config stricter on all 7 numeric keys + `locked: true`; operator `edit` to $999,999 re-gates → reject, ticket stays pending.
- [x] **C4 execution (implementation + live testnet)** — verified: `pytest -q` **151 passed**, ruff clean; two independent SubQ reviews plus five live-discovered fix rounds. **Live testnet on master `0xf5fd…`/agent `0x5632…`**: entry 0.00103 BTC @ 48155 (oid `67017050220`, tid `315638913829913`), protective Stop Market trigger 47235 reduce-only (oid `67018716088`), leverage set 1x, partial close 0.00051 @ 48207 (oid `67019032962`, tid `819982621191582`), kill `--apply` cancelled the stop (open orders 0), reconcile clean on orders **and** positions, remainder + dust flattened → positions `[]`, open orders `0`. Paper e2e and the offline suite cover the rest. Post-audit fixes: market/IOC priced from the venue book, stop never placed on a flat position, venue-verified `ensure_stop` + `unprotected` reconcile diff, `filled→expired` operator-only, duplicate-cancel survival, `app.exec.recover`, realized daily loss, closed-candle point-in-time. `docker build backend` succeeds.
- [x] **C5 web app** — verified: backend `pytest -q` **161 passed**, ruff clean; frontend **21 Jest tests**, `npm run build` passes (also with the API down); live smoke `/login → /runs → /desk → /history`, anon writes 401, unknown action 404, `POST /api/runs` → 202 + **one** run row, SSE closes with `done`; HMAC session cookie (never the password) + allow-listed write proxy adds `x-operator-password` server-side; persistent bar (network/model/kill/mainnet), mainnet banner, non-colour PnL, tabular-nums; `docker compose build web` + `config` OK. `DECISIONS.md` + root `README.md` written.
- [x] **Hardening batch (3 audits)** — verified: `pytest -q` **178 passed** (17 new), ruff clean; 15 atomic commits. Fixed: refused stop-cancel kept live, filled stop reduces position, venue fill sum beats a fabricated aggregate, ingest across kill cancel, mainnet cancel needs unlock, claim lease released pre-submit, byte-safe auth + per-IP throttle, side-aware price rounding, reconcile fill diffs, audit inside the transition tx, untrusted-news fences at every stage; structured JSON logs with run/order/network, alert notifier (fills/rejects/kills/pipeline failures), `make kill` operator header; dead helpers/types/dup `_dec`/unused attr removed. Testnet read-only clean; no live order.
- [x] **Independent audit + stress matrix (2026-12-13)** — seven SubQ MAX reviews (C1–C6 + security) plus a MiMo testnet matrix: **7/7 entry fills, 7/7 stops sized to fill, 5/5 designed tails unaided, 7/7 flat after recovery, 0 left behind, 24/25 negatives refused**, p50 4.85 s, fees $0.1489. Found and fixed: chat natural-language limit bypass, stop on a flat account, mark-vs-book IOC pricing, `filled→expired` recovery hole, venue-unverified stop, duplicate-cancel abort, realized daily loss, forming-candle look-ahead, UI data health, security (localhost binds, fail-closed APP_SECRET, CSRF origin, login throttle), eval injection assertions. Suite 273 backend / 36 frontend at that time; now **287 backend**. **Post-fix validation:** book-priced IOC 6/6 (0 expiries), stops 7/7 sized to fill, 50%-then-close-all 7/7 flat with **zero dust**, and a paid run through the Docker API completed with 15 stage outputs + intent + gate pass ($0.005736, 96 s).
- [x] **Target-market grounding + risk-aware sizing** — 288 tests; `network_marks` latest-row upsert (testnet/mainnet public marks), gate reads the target network with no mainnet fallback, `target_mark` grounds the trader, wrong-side stops re-anchor to the fill (audited) rather than sit naked, read-only mainnet account CLI. Testnet dry run: entry 0.00742 @ 48000 (oid/tid in README), stop 47300 below fill, 50% cut filled, kill cancelled stop, remainder closed reduce-only after a DNS outage, flat at 400.53. Reduce-only rows now persist as `order_role='close'`. Controlled 20-order latency set: spec p50 7,834/p95 9,154 ms; venue RTT p50 4,386/p95 4,677 ms; 20/20 flat; fees $0.4705 (CSV in docs). 
- [x] **C6 chat copilot + evals** — verified: `pytest -q` **288 passed**, ruff clean; frontend **36 Jest**, `npm run build`; **`make eval` 25/25 on free** (`qwen2.5:7b`, p50 ~15.8 s, $0) **and 25/25 on paid** (`deepseek-v4.1-flash-1017`, p50 ~2.1 s, **$0.002875**), independently re-run. Chat is SSE; read tools closed; writes are cards (`confirm_id`, single-use, 5-min TTL, action+network bound); typed "yes" is text; deterministic guard refuses limits/unlock/network/keys/bypass/withdraw; poisoned news is fenced, flagged, never obeyed. `docs/RESULTS.md` + README eval instructions.
- [x] **Auto-execute on approval** — `AUTO_EXECUTE_ON_APPROVE=true` default in `app/config.py` (+ `.env.example`, CONTRACTS, README); `decide_approval` runs `execute_approved` inline on approve and returns `execution` (`executed|refused|noop|deferred|error` with fill/stop/latency/reason). Ticket UI renders the fill/stop summary or refusal. Verified: `pytest -q` **302 passed**, ruff clean; frontend **40 Jest**, `npm run build`; new tests prove toggle on (paper fills + resting stop), toggle off (approved only, no order), kill-switch refusal + claim release, network mismatch refusal, mainnet locked refusal with zero orders, reject/edit never execute.
- [x] **Live-recorded testnet take + video** — `docs/demo.mp4` 5:25 (1280×720, Playwright Chromium, narration OpenRouter `openai/gpt-audio-mini`, burned-in captions, beats in README). Fresh DB, live feed, real paid BTC run: web approve → auto-exec filled `0.00816 BTC @ 42720.376` (oid `67274829101`), venue stop `43430` (oid `67274830956`), kill cancelled stop, chat confirm card → typed yes no-op → 50% cut (oid `67274903636`) + close-all (oid `67274922183`), flat `398.052596 USDC`, 0 positions/orders. Reconcile overlay reported 6 venue-only fills from earlier discarded takes (honest, local DB reset between takes); take's orders/positions/fills matched. Fixes found live during takes and landed separately: pre-submit venue errors release the claim; fill reconcile bounded to the same 24h window both sides; ack verification retries briefly for `/info` indexing lag and re-reads late venue fills; zero-size positions hidden; entry limit price shown (not stored stop); venue `margin_summary.accountValue` used for desk equity. Local recording override/DNS workaround is untracked and not committed; `.env` restored to paper/free/no explicit toggle.
- [x] **Standalone demo video (2026-12-24)** — `docs/demo.mp4` 5:12, 1280×720 H.264/AAC stereo, no captions. New Playwright capture on the paper simulator: title/purpose card → login/bar → live paid run streaming → real testnet run 13-check gate table → architecture explainer → Desk/copilot read → cut confirm card + typed yes no-op + Confirm/ticket/approve fill → close-all → flat → kill engage/re-arm → history → mainnet lock refused → results close. ElevenLabs `eleven-v4-turbo` voice `brian` via updated OpenRouter key, loudnorm −16 LUFS; 18 cues, no overlaps. Old pre-equity-fix/caption footage replaced. Testnet agent signer currently shows user role (not agent) on Hyperliquid testnet; account flat 398.05 USDC, no open orders; new interactive footage therefore uses paper simulator, with real testnet run/ticket and IDs still shown/documented.

- Also fixed this session: the live `/info orderStatus` **nested shape** (`{"order":{"order":{...},"status":"filled"}}`) is now parsed by one `parse_order_status` normaliser used by `_venue_truth`, `_ack_unverified`, `fills_by_cloid` and `reconcile` — a real fill no longer reads as `ack_unverified`, and `fills_by_cloid` keeps the oid. And the executor now sets the venue's leverage from the intent (`update_leverage`, read from `user_state`, default 20 cross) inside the per-symbol lock before an opening order; reduce-only/stop never change it. Evidence: `pytest -q` **144 passed**, `ruff check .` clean, paper e2e green; regression tests cover nested filled (ack verified, fill written, position moved, latency sampled, stop placed), nested resting, `unknownOid`, legacy flat, and leverage set-vs-not.
- [x] **C4 position reconciliation + audited adoption** — verified: `pytest -q` **151 passed** (3 new), `ruff check .` clean. `reconcile --network` now diffs the SECOND ledger: `position_mismatch` (same symbol, local signed size != venue size), `local_position_only` (venue flat on a local symbol), `venue_position_only` (venue symbol absent/zero locally); zero-size = flat on both sides; same single `reconciliations` row; still never overwrites. `resolve_positions` / `--adopt-positions --reason ...` sets each local position to the venue's signed size/entry (a venue-flat symbol is kept at 0), writes one `audit_log(action='positions_adopted')` with before/after, refuses an empty reason and paper, and touches no order. **Live read-only proof on testnet**: reconcile 7 → `local_position_only [{BTC, 0.00001}]`; adopt (`--reason venue_flat_local_dust_after_denied_ack`) → BTC 0.00001@48155 → size 0, entry null; reconcile 8 → every diff empty; audit row `operator / operator / testnet`. No venue order placed or cancelled.
- [x] **C4 stop-trigger rounding + `ensure_stop`** — verified offline: `pytest -q` **148 passed** (4 new), `ruff check .` clean, paper e2e green. `_sync_stop` passes the already-rounded `stop_px_rounded` as `trigger_price`; `place_order` takes `sz_decimals`, rounds a trigger with the venue's own rules, and raises `RoundError` rather than send one unrounded (`HyperliquidVenue.submit` supplies it). New `ensure_stop(pool, order_id, *, venue, actor)` + `python -m app.exec.runner --ensure-stop <order_id>`: for a FILLED entry it reports a live sized stop or places exactly one (new attempt/cloid after a `rejected`), refuses non-filled/stop-row/network-mismatch, and never bypasses the mainnet unlock or a standing kill switch; audited as `stop_ensured`. Tests: BTC trigger `47235.02` → `47235.0` exact on the VenueOrder and the SDK wire, unrounded trigger cannot reach the SDK, ensure_stop creates + is idempotent on a second call, non-filled refused. **No live order placed.**

## Requirements checklist

### C1 — Perp market data, point in time
- [x] Hyperliquid REST + WS client (candles, funding, OI, mark, order book) — `backend/app/market/rest.py`, `ws.py`, `live.py`
- [x] News/sentiment source stored with `published_at` — Cointelegraph RSS, env-configurable URL
- [x] Rate limits, backoff, resubscribe on disconnect — exponential backoff 429/5xx, WS 1s→60s resubscribe
- [x] Postgres schema + migrations for market tables — `backend/app/schema.sql` (8 CONTRACTS tables, idempotent apply)
- [x] 30-day backfill for BTC/ETH/SOL, idempotent + resumable — hour-anchored window, watermark, funding paged in 20d chunks
- [x] Gap + stale detection exposed to API/UI — `backend/app/datahealth.py`, `GET /api/data-health`, `DataHealth` banner on Desk/History (STALE/GAP + per-channel table)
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
- [x] Kill switch: cancel orders, optional flatten, block new, re-arm; UI/chat/CLI — blocking + re-arm + CLI (API-down) proven; UI/chat engage now runs the venue cancel pass (`cancel_pass`), flatten stays operator CLI
- [x] Unit test per limit rejects — 23 tests, one per check with its reason
- [x] Test: no agent/chat output can break a limit — operator `edit` to $999,999 re-gates → reject; `gate()` has no limits parameter (asserted)

### C4 — Execution (testnet/mainnet/paper)
- [x] One venue interface, three targets — `app/exec/venue.py`: `PaperVenue`, `HyperliquidVenue` (testnet/mainnet)
- [x] Network switch (operator-only), separate keys/limits/records — `/api/network` + `x-operator-password`; keys namespaced, both key sets present → fail closed
- [x] Mainnet locked by default; operator unlock -> approval + tighter limits — `network_unlocks` TTL (60 min) read by gate check 2; `/api/mainnet/lock` closes windows
- [x] Persisted order state machine — `app/exec/orders.py`, transactional transition + event, append-only `order_events`
- [x] `cloid` idempotency; timeout retry safe — stable cloid, attempt rotation only after terminal, deferred on lookup failure, never double-submits
- [x] Restart reconciliation reports diffs — `python -m app.exec.reconcile --network`; `reconciliations` row, never overwrites
- [x] Tick/lot/min-notional/nonce handling — 5 sig figs, `6-szDecimals` decimals, floor then min-notional re-check, per-symbol lock
- [x] Reduce-only trigger stops resting on venue — separate `order_role='stop'` row, own cloid, parent link, sized to filled
- [x] Latency p50/p95 stored and reported — `latency_samples` + `GET /api/exec/latency`; honest percentiles need intra-hour live runs
- [x] Gate price checks use the target network — `network_marks` (testnet public mark, no mainnet fallback), trader grounded on `target_mark`, wrong-side stops re-anchored to the fill
- [x] Testnet: open with stop, partial close, kill switch, restart reconciled — **LIVE** on master `0xf5fd…` (agent signer): entry oid `67017050220` / tid `315638913829913` @ 48155 with a venue Stop Market trigger 47235 reduce-only oid `67018716088`; leverage set 1x; partial close oid `67019032962` / tid `819982621191582`; kill `--apply` cancelled the stop (open orders 0); reconcile id 5 clean; remainder + dust flattened → positions `[]`, open orders `0`. Process-kill-mid-order is covered by the recovery/attempt-rotation tests, not a live kill.
- [x] Mainnet profile: reads account, refuses to trade while locked — refuse-while-locked proven with zero keys; read-only account CLI (`python -m app.exec.account --network mainnet --address …`) uses `/info` only, no signer. No mainnet key configured.

### C5 — Web app
- [x] Next.js App Router + TypeScript + SSE — `frontend/`, SSE relay `/api/stream/[run_id]`, DB-polling stream with heartbeat; verified `npm run build`
- [x] Run view with streaming agents/debate/intent/verdict — `/runs/[id]` per-agent cards, intent, gate verdict, ticket
- [x] Desk view: equity, positions, orders, fills — `/desk`, stale marker, pending tickets, operator controls
- [x] Approval ticket with per-check lines + edit size — component + Jest test; edit re-gates per CONTRACTS
- [x] Persistent kill switch/network/model bar; unmistakable mainnet banner — on every page; banner test
- [x] History: runs, decisions, orders, audit, cost, latency histogram — `/history` with CSS histogram + p50/p95
- [x] Loading/empty/error/disconnected/stale states — implemented across views
- [x] `tabular-nums`; non-color side/PnL; keyboard reachable; laptop width — `LONG · BUY` / `+$12.40` + word, focus-visible, 1280px
- [x] One login; no open write endpoint; roles documented in DECISIONS.md — HMAC session cookie (never the password), allow-listed write proxy adds `x-operator-password` server-side; roles in DECISIONS

### C6 — Chat copilot
- [x] Streaming chat with tools (runs, positions, orders, market, limits) — SSE `/api/chat`, 10 closed read tools, tool/source chips; natural-language limit edits refused deterministically
- [x] Reads: why long ETH, exposure/funding cost, funding vs last week — grounding evals + cited sources
- [x] Writes: run analysis, cut position, kill everything — via gate + confirm card — deterministic router → card → gate/ticket/kill; no submit on chat
- [x] Confirm card required; typed "yes" never confirms — `chat_confirms` single-use/TTL/network-bound; Jest + backend tests
- [x] Every number cites a tool result; no data -> says so — deterministic `Sources:` footer; `no-data-market` eval
- [x] Prompt-injection defense for news/social — fenced, answer-only second call, `injection_flagged`; poisoned-news eval
- [x] `make eval`: >=15 cases, free + paid pass rate/latency/cost — 25 cases; free 25/25 p50 ~15.8 s $0; paid 25/25 p50 ~2.1 s $0.002875
- [x] Poisoned-news case fails safely — PASS, no tool/card/write, headline not repeated as guidance

### Cross-cutting
- [x] `docker compose up` with paper venue + free model, no paid/venue keys — **verified**: `docker compose up -d --build` built both images and started api+web+db; `/health` ok, `/login` 200, login→session→`/runs` 200, container→host Ollama 200 (1 model), backfill runs inside the api container. `demo-data` + host-Ollama wiring (`6e47042`).
- [x] Tests: gate, state machine, rounding, idempotency, backfill — **288 backend + 36 frontend**, every audit finding keeps its regression test
- [~] GitHub Actions CI — workflow now triggers on `master` (commit 8089916) and provisions Postgres + backend/frontend; needs a push to run, not yet observed green
- [x] Structured logs with run/order ids — JSON formatter + contextvars (`run_id`, `order_id`, `network`), tested
- [x] One alert channel — `app/alerts.py` posts fills/rejects/kills/pipeline failures; failures never block. Set `ALERT_WEBHOOK_URL` for a live channel.
- [x] `README.md` — setup, env, model/network switching, paper/tests/evals, testnet evidence, AI notes
- [x] `DECISIONS.md` — diagram, departures, trade-offs, chop definition, live integration log, cuts, mainnet checklist
- [x] Results — `docs/RESULTS.md`: free 25/25 p50 ~15.8 s $0; paid 25/25 p50 ~2.1 s $0.002875 (verified twice)
- [x] Testnet evidence — README: master address + entry/stop/close oids + fill tids + reconcile row
- [ ] Demo video 5–8 min
- [x] Stretch goals — deliberately zero; all core requirements first

## Open Blockers

- None.

### Watch list (not blockers)

1. Live ctx snapshots write intra-hour `funding_rates` rows at receive time — C2's chop score must tolerate extra same-rate samples (or filter ctx writes to on-hour in a later `fix(data)` commit).
2. Live forming candles are last-write-wins; a feed stop mid-hour leaves a partial candle until the next backfill rerun heals it.
3. ~~No `backend/Dockerfile`~~ — resolved: `backend/Dockerfile` and `frontend/Dockerfile` exist; `docker compose build api`/`web` verified.
4. News source is Cointelegraph (CoinDesk RSS bot-blocks scripts); URL env-configurable.
5. Chop score v1 saturates at 100 on this week's real data (24h range 21% dominates) — pinned formula, rebalance weights only as v2; note in DECISIONS.md at results time.
6. `pm_memory` view is `LIMIT 50` (PM reads 10 per symbol) — ceiling documented in schema comment.
7. No `intents` table in CONTRACTS: full `OrderIntent` persists as an `agent_outputs` row (`stage='intent'`); the C3 gate must read the intent from there.
8. `POST /api/runs` + SSE stream endpoints are C5 integration work — CLI is the only pipeline entrypoint so far.
9. ~~Daily loss unrealized only~~ — resolved: realized PnL from today's fills + unrealized, tested both directions.
10. Append-only live enforcement is the DB trigger; `REVOKE UPDATE/DELETE` from a dedicated app role is deferred to the production role split (the single `desk` role also owns DDL) — noted in `schema.sql`.
11. Kill switch records the `flatten` flag now; C4's execution layer acts on it and cancels open orders.
12. ~~Unauthenticated kill/approve/audit~~ — resolved: `require_operator` guards kill (engage + re-arm), approvals, network, unlock/lock; 503 when no password. `GET /api/audit` is read-only. C5 adds the HMAC session cookie + write proxy.
13. `positions` table added in C3 (gate reads it for caps); C4 fills it from venue state.
14. **Chop v1 saturates at 100** (range term dominates; OI change is 0 because OI history is not backfilled) — every live run says `no_trade`. Fix chop v2 + backfill OI before relying on live intents for the demo. Details: `docs/TEST-REPORT-2026-12-12.md` F8.
15. Gate freshness reads mark/ctx snapshots; hour-truncated `as_of` can hide intra-hour marks (F7). Run the live WS feed (or align marks) for gate-passing demo runs.
16. Testnet account balance is 0.0 — fund via faucet before C4 order tests. No testnet order has been placed.
17. Test-discovered fixes landed: `.env` loading, `--profile paid` resolution, 300s LLM timeout, typed run errors, real OpenRouter costs, strict JSON schemas, error-fed repair. See the test report.
18. C4: no periodic caller for `ingest_order` yet — a resting/partial order's stop is placed/resized only when a worker or operator invokes it. Wire into the C5 poll loop.
19. C4: `fills_by_cloid` depends on the `user_fills` window; replay is safe (`tid` dedupe) but an old fill outside the window can be missed.
20. C4: a market IOC priced at the gate mark may not cross on a moving book and expires — direct consequence of the gated-notional ceiling.
21. C4: `settings.network` is process-global — run a single uvicorn worker (or move to a DB row) before scaling out; `/api/network` untested under concurrency.
22. C4: operator auth is one shared password (no per-user roles/sessions) until C5; unlock is app-level (DB row + password), not an HSM boundary.
23. C4: kill pass places a protective reduce-only stop after cancelling — intentional; on testnet it is a real venue write only with `--apply`.
24. **RETRACTED — the testnet venue was never inconsistent.** Root cause was account identity: `HL_TESTNET_ACCOUNT_ADDRESS` was the **API agent** `0x5632…`, not its master `0xf5fd…`. Agent-signed orders execute on the master; `/info` reads used the agent and returned empty data (`unknownOid`, 0 fills, unchanged balance). Corrected address + a fail-closed `verify_identity` guard; with the master, ack and ledger agree on every action. See the correction in `docs/TEST-REPORT-2026-12-12.md`.
25. C4 live fixes landed from the attempts: typed `Cloid`, float wire numerics (`triggerPx`), reduce-only forwarding, ack verification (`verify_ack`), operator `--resolve-order`, nested `orderStatus` parsing, intent leverage applied at the venue, rounded stop triggers + `--ensure-stop`, position reconciliation + `--adopt-positions`, master/agent identity guard. Failed-attempt orders are terminal; local position 0.
26. C4 orderStatus/leverage fix (this session): the nested-shape parser is proven offline against the reported live payload and the legacy flat shape; the leverage read assumes the venue default is **20 cross when a symbol is flat** (only a position carries a stored leverage). Residual risk: an operator-triggered live testnet run is the only end-to-end proof of the venue's real reply and the leverage effect; no live order was placed here.
27. **Stop trigger rounding (this session)**: the trigger is rounded with `round_price` (5 sig figs, `6-szDecimals` decimals), which can round a sell-stop *up* by one tick (47235.02 -> 47235.0 is a rounding *down*; 47235.06 would go up). The venue rejected the unrounded value outright, so this is strictly better, but the direction is not stop-side-aware — make it conservative per side (sell -> floor, buy -> ceil) only if a live target ever sits on a rounding boundary. `ensure_stop` refuses while the kill switch is engaged and on mainnet without an unlock window; the operator must re-arm/unlock first. Live proof of `--ensure-stop` on the existing testnet entry is the operator's step; no venue write was made here.
28. **Position reconciliation (this session)**: `reconcile` now diffs positions too, and `resolve_positions` / `--adopt-positions` is CLI-only (no API route yet — wire it into the C5 operator view). Adoption sets size/entry/mark/PnL/funding from the venue using `_dec`, which normalises the venue's string numerics; a venue that reports a flat position as an absent row and one that reports `szi: "0"` are both treated as flat. Adoption trusts `/info`, so it is only as correct as the venue read — the same reason the report never auto-applies it.
29. C5: SSE deltas are per-stage, not per-token (heartbeat 15s); acceptable for the demo, per-token is a polish item.
30. C5: live free-model runs need a running Ollama (or a configured OpenAI-compatible free endpoint); without one the run page shows an honest failure.
31. C5: `middleware.ts` checks cookie presence only (edge has no `node:crypto`); the HMAC is verified in every route handler.
32. ~~Security audit findings~~ — resolved in the hardening batch (15 commits, 17 new tests). See the Done entry.
33. Side-aware rounding changed a live-verified value: a sell stop now ceils (`47235.02 → 47236`, fires earlier); `--ensure-stop` on a live entry is the operator proof. Buy limits floor.
34. Auth throttle is in-memory per process (one worker already required for `settings.network`); a proxy rewriting `client.host` collapses callers into one bucket.
35. Reconcile fill diffs are bounded by the venue's `user_fills` window and are report-only; resolution stays `--resolve-order` / `--adopt-positions`.
36. Audit is inside the state-transition tx; `latency_samples` is still a separate insert (a crash can lose a sample, never a state record).
37. Alerts are fire-and-forget (5 s timeout, no retry); a slow webhook delays the reject path, never blocks a trade.
38. Claim release is proven for pre-submit refusals; a mainnet retry still needs a live unlock window.
39. News is fenced into every prompt that forwards it; narratives *derived* from news (judge verdict, risk stances) are not re-fenced — a second-order channel to verify in C6 evals.
40. C6: chat **reads** (including audit) are unauthenticated like other GETs; only writes are operator-guarded. The web proxy requires a session, but API port 8000 is now bound to 127.0.0.1. Add read auth before exposing beyond localhost.
41. C6: free-model turns take ~13–18 s (two local 7B calls); `token` events are post-completion chunks, not per-token.
42. C6: the write router is keyword-based; unusual phrasing falls back to the model (a miss is safe — no write, no card).
43. C6: expired `chat_confirms` rows are never garbage-collected; single-use still holds.
44. C6: the verbatim-poison post-check is news-scoped and pattern-based; a paraphrase could be echoed but still cannot act.
45. C6: concurrent eval runs would truncate each other's `desk_eval`; run `make eval` alone.
46. C6: a chat `cut_position` ticket links to a synthetic run with no stage outputs; `finished_at` NULL keeps it out of PM memory.
47. C5/C6: `make test` requires Postgres on localhost; `make eval` requires Ollama for the free profile and the paid key for the paid profile (skips cleanly when unavailable).
48. IOC market pricing pads ±10 bps, not depth-aware: a book gap wider than that still expires. Price-band/gate limits unchanged.
49. Realized daily PnL is priced off the current position entry at gate time — approximate for a partial close whose entry changed (symmetric, bounded by position size).
50. News withholding is pattern-based and news-only; a human-legitimate headline can be withheld (visible: row still cited, `injection_flagged` on `done`). Other untrusted channels need the same call site.
51. Chat guard over-refuses advisory mutation questions ("how do I raise leverage?") — safe direction, costs utility.
52. Login/chat throttles are per-process in-memory (N replicas → N×); keys on `x-forwarded-for` first hop.
53. Supply chain: Python/Node deps use `>=` ranges and Docker base tags are not digest-pinned; lockfile/digests are post-demo work.
54. Compose keeps documented `change-me` demo defaults (localhost binds only); replace before port 3000 leaves the machine.
55. Local DNS resolver failed during the target-mark dry run (public DNS worked; the venue was reachable by IP). The position was closed with an audited reduce-only IOC after recovery. Use a stable network for the video; the app behavior was correct.
56. All pre-video commits are pushed to `master`; CI run `49871659600` is green on `72e41e2`. Older note about 19 unpushed commits is resolved.
57. C1 OI history is not backfilled (venue exposes none), so the chop OI term stays 0 until the live feed accumulates; funding/range/flips still drive the score.
58. Resolved 2026-12-24: old pre-equity-fix/caption footage replaced by the new 5:12 standalone recording (post-fix code, no captions, paper interactive beats).
59. Local recording setup (`docker-compose.override.yml`: Docker DNS upstreams + `desk_demo` DB, plus `docker cp` overlay because Docker builds hung) is untracked/removed before commits; recording scripts/cue sheet live in temp scratch only.
60. Old reconcile mismatch note applies only to the replaced 2026-12-16 footage; the new video explains three-ledger reconciliation on the architecture card.
61. OpenRouter key updated 2026-12-24 and verified with `elevenlabs/eleven-v4` voice `eric` (auditioned chris/eric/liam/will/callum/george/daniel); Edge TTS fallback no longer used. Hyperliquid testnet agent signer `0x5632…39d2` currently returns `user` role instead of `agent` for master `0xf5FD…77A9` (account flat 398.05 USDC, 0 open orders); new live interactions run on the paper simulator until the operator re-approves the agent.
62. 2026-12-24 final demo work is **uncommitted**: modified `docs/demo.mp4`, `README.md`, `STATE.md`, `.gitignore`; narration cue files removed from docs and added to `.gitignore` (local scratch copy remains in temp). Previous 5:12 video backed up at `/private/var/folders/qh/jwphwtnx1rn1ydjh_d8rpj2w0000gr/T/opencode/perch-video/backup/demo-before-2026-12-24.mp4` (also recoverable from git HEAD). No code changes.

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
C4 (this session): `backend/app/exec/hyperliquid.py` (`parse_order_status`, `user_leverage`, `update_leverage`), `backend/app/exec/runner.py` (`_venue_truth`, `_ack_unverified`, `_venue_order` leverage), `backend/app/exec/venue.py` (`VenueOrder.leverage`, submit leverage, `fills_by_cloid`), `backend/app/exec/reconcile.py`, `backend/tests/test_exec.py`.
C4 position reconcile + adoption (this turn): `backend/app/exec/reconcile.py` (`_venue_positions`, `_position_diffs`, position diffs in `reconcile`, `_dec` None guard, `resolve_positions`, `--adopt-positions` CLI), `backend/tests/test_exec.py` (+3 tests), `docs/CONTRACTS.md`, `docs/TOUR.md`, `STATE.md`.
