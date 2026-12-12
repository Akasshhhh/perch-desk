# Pre-C4 Test Report — 2026-12-12

Scope: verify C1/C2/C3 work end-to-end with the real OpenRouter paid profile and local Ollama
free profile, prove the safety boundaries, and surface defects before C4 execution work starts.
No application feature work was done; every code change below is a test-discovered defect fix.

Environment: macOS, Python 3.12, `opencode v2.0.18`, Postgres 16 (docker `db`), Ollama
`qwen2.5:7b`, OpenRouter `deepseek/deepseek-v4.1-flash-1017`.
Secrets: `.env` read for tests; **no key values are recorded here**. Testnet account address
was read-only queried; no order was placed.

## 1. Results summary

| Check | Result |
| --- | --- |
| Backend test suite | **56 passed** (unchanged baseline) |
| `ruff check .` | clean |
| Live free-tier BTC run | ✅ `no_trade`, 9 stages on `qwen2.5:7b`, 11,466 in / 3,099 out, **$0.00** |
| Live paid-tier BTC run | ✅ `no_trade`, 9 stages on `deepseek/deepseek-v4.1-flash-1017`, 38,561 in / 8,715 out, **$0.0039** |
| Live paid ETH run | ✅ `no_trade` after strict-schema + repair fix, **$0.0037** |
| Live paid SOL runs (x2) | ✅ `no_trade`, **$0.0035 / $0.0031** |
| Mainnet lock | ✅ live gate call → `reject: network_locked: mainnet is locked; operator unlock required` |
| Network isolation | ✅ verdicts/audit stored per network (mainnet 1 reject; paper 2 pass / 3 reject; zero mixing) |
| Testnet connectivity | ✅ HTTP 200, account reachable, **balance 0.0** → faucet still needed |
| Data freshness | ✅ backfill refreshed to now: 720 candles/symbol; marks/OI/book snapshotted |
| `.env` loading | ✅ after fix (was inert) |

Real OpenRouter spend during testing: **≈ $0.015** (five paid runs). Ignore the `runs.cost_usd`
sum of $19.13 — one pre-fix run used stale Groq per-1K prices (finding F4).

## 2. Defects found and fixed

### F1 — `.env` was never loaded (critical)
`pydantic-settings` had no `env_file`, and providers read `os.environ` directly. Every live run
silently ignored the user's keys.
Fix: `backend/app/config.py` → `load_dotenv(override=False)`; `python-dotenv` added to
`backend/pyproject.toml`.

### F2 — `--profile paid` always ran the free provider (critical)
`ProviderSet.for_role()` returned `base["free"]` unless a per-role override existed, so paid
runs silently used Ollama (observed as a 300s ReadTimeout with 0 tokens).
Fix: `ProviderSet.default_profile` set by `run_one()`; `for_role` = override → default_profile →
free. Verified: paid runs now record `model_profile=paid` and `deepseek/...` on every stage.

### F3 — 120s HTTP timeout + empty error strings
Cold Ollama loads and slow routes exceeded 120s; `httpx.ReadTimeout` has an empty `str()`, so
`runs.error` stored `""`.
Fix: default timeout 300s (`LLM_TIMEOUT_S` override); runner persists
`f"{type(e).__name__}: {e}"`.

### F4 — Cost accounting off by ~4 orders (critical for budget)
`config/models.yaml` still carried Groq prices ($0.59 / $0.79 per 1K) → a $0.002 run was billed
as $19.11 and tripped the $0.50 budget.
Fix: paid rates set to OpenRouter actual ($0.000045 / $0.00025 per 1K in/out); defaults point at
OpenRouter.

### F5 — Model echoed the JSON schema / omitted conditional fields
`response_format: json_object` was too weak: DeepSeek returned the schema text, and
`TraderPlan(action=order)` omitted required fields. The repair message was generic, so a
temperature-0 model repeated the same output.
Fix: strict `json_schema` for the paid profile (`json_schema: true` in `models.yaml`) and the
repair loop now feeds the exact validation error (both retries). Verified: the ETH case that
failed now completes.

### F6 — Stale market data at test start
Marks/OI/book had last been written 2026-12-05; the gate's freshness check reads marks.
Fix (operational): 30-day backfill rerun (720 candles/symbol) + fresh ctx/book snapshot.
Implication: for gate-passing paper runs the live WS feed must be running (or ctx snapshotted),
not just the candle backfill.

### F7 — Hour-truncated `as_of` vs intra-hour marks
Fresh marks at 23:22 are (correctly) invisible to a run with `as_of=23:00`, so models saw stale
data and declined. Not a point-in-time bug — a test-timing artifact.
Implication: live demo runs should use `as_of = now` (or marks aligned to the hour), else the
freshness check falsely fails.

### F8 — Chop score saturates at 100 → all live runs say `no_trade`
Every live run (BTC/ETH/SOL, free and paid) declined. Trader reasons cite `chop score 100`,
range 4.78–21.3%, 0–37 funding flips. Components confirm the range term dominates and OI change
is 0.0 (no OI history was backfilled).
Impact: no live-model intent has yet reached the gate; demos relying on live models would show
only "no trade". `DECISIONS.md` must define/justify v1, and v2 should normalise the range term
and populate OI history.

## 3. Database evidence

```sql
-- Paid run stage attribution
SELECT role, stage, model FROM agent_outputs
WHERE run_id='bc69ee7c-10ba-47d3-bf9d-4b1e4e372ccd' ORDER BY created_at;
-- all 9 stages: deepseek/deepseek-v4.1-flash-1017

-- Free run attribution
SELECT model, count(*) FROM agent_outputs
WHERE run_id='391e2159-fc2f-4962-b374-f65f6108430a' GROUP BY 1;
-- qwen2.5:7b | 9

-- Network separation
SELECT network, verdict, count(*) FROM gate_verdicts GROUP BY 1,2;
-- mainnet reject 1 | paper pass 2 | paper reject 3
```

## 4. C4 readiness

Cleared:
- Paid and free providers both complete a full pipeline run.
- Cost accounting is accurate; per-run budget is meaningful.
- Gate works and is network-isolated; mainnet lock proven.
- Structured outputs are reliable enough to reach the trader stage.

Still open before C4 "done" can be claimed:
1. **Testnet account balance is 0.0** — fund via faucet before order tests.
2. **No live-model intent has reached the gate** (F8) — either fix chop v2/OI history first, or
   exercise the gate in C4 with the deterministic fake provider (already proven) and use live
   models only for the demo narrative.
3. **Chop/OI data quality** (F8) — backfill OI history; normalise range term.
4. **No Dockerfiles** — full `docker compose up` cannot build `api`/`web` yet.
5. Alert webhook not configured.

## 5. Reproduce

```bash
docker compose up -d db
cd backend
.venv/bin/pytest -q && .venv/bin/ruff check .
.venv/bin/python -m app.backfill --days 30 --symbols BTC,ETH,SOL
.venv/bin/python -m app.news
.venv/bin/python -m app.agents.run --symbol BTC --profile free
.venv/bin/python -m app.agents.run --symbol BTC --profile paid

# safety proofs
NETWORK=mainnet .venv/bin/python - <<'PY'   # expect reject: network_locked
...  # see §3 / C3 test suite
PY
```

## 6. Files changed by testing

- `backend/app/config.py` — dotenv loading
- `backend/app/agents/providers.py` — timeout/env, profile-aware resolution, strict json_schema, error-fed repair
- `backend/app/agents/runner.py` — profile application, typed error persistence
- `backend/pyproject.toml` — `python-dotenv`
- `config/models.yaml` — correct OpenRouter prices + json_schema flag
- `docs/TEST-REPORT-2026-12-12.md` — this report

No backend trading logic, frontend, DB schema, or eval code was otherwise modified.

## Addendum — C4 live testnet attempts (2026-12-12)

Four authorized attempts were made against Hyperliquid **testnet**, all through the app's
gate → approval → executor path. Each stopped under the hard-stop rules; the account ended
flat at 500.0 USDC every time and no local position was left behind.

### Defects found and fixed by the live attempts
1. `cloid` passed to the SDK as `str` → `AttributeError` before signing. Fixed with a typed
   `hyperliquid.utils.types.Cloid`; the venue now echoes the cloid in its ack.
2. `triggerPx` passed as `str` → SDK `float_to_wire` `ValueError`; **no protective stop ever
   reached the venue**. Fixed with floats at the wire boundary + a test that drives the real
   SDK serializer.
3. `reduce_only` was not forwarded to the venue order (DB true, wire false). Fixed and tested.
4. A fill ack was recorded without corroboration. Now `verify_ack` requires `orderStatus` or
   `fills_by_cloid` to confirm; a contradiction leaves the order non-terminal, writes
   `ack_unverified` + `exec_unverified`, and returns `deferred` — no phantom position.
5. Operator resolution (`--resolve-order ... --state expired --reason ...`) added for audited
   divergence cleanup; `filled -> expired` is the single operator-only edge.

### CORRECTION — the venue was never inconsistent; it was an account-identity bug

The earlier section (retained below for the audit trail) concluded the testnet ledger was
broken. That was wrong. The configured `HL_TESTNET_ACCOUNT_ADDRESS` was the **API agent**
`0x5632…39d2`, not its **master** `0xf5fd…77A9`:

```
userRole(0x5632…) -> {"role":"agent","data":{"user":"0xf5fd0711…77a9"}}
userRole(0xf5fd…) -> {"role":"user"}
```

Orders signed by the agent execute on the **master**; every `/info` read used the **agent**
address, which returns empty account data. That single mismatch explains `unknownOid`, zero
fills, empty open orders and an unchanged balance. Once the account address was corrected to
the master, `/exchange`, `orderStatus`, `user_fills` and `user_state` agreed on every action.
A fail-closed identity guard now refuses to build a venue when the account is an agent.

Two further app bugs surfaced during the corrected live run and were fixed:
`/info orderStatus` arrives **nested** (`{"order":{"order":{...},"status":"filled"}}`) and was
read flat (a real fill looked `ack_unverified`); and the protective stop sent its **raw**
stop price as `triggerPx` (`47235.02`, while BTC allows one decimal), so the venue rejected it.
Triggers are now rounded at the adapter boundary and `--ensure-stop` recovers a filled entry
without a second entry.

### Final successful testnet round trip (master `0xf5fd…77A9`, agent `0x5632…39d2`)

| Step | Venue evidence |
|---|---|
| Entry | limit 48199 IOC, filled 0.00103 BTC @ 48155, oid `67017050220`, tid `315638913829913` |
| Protective stop | Stop Market, trigger **47235.0**, reduce-only, size 0.00103, oid `67018716088` |
| Leverage | venue set to **1x cross** (was default 20x) |
| Partial close | 0.00051 @ 48207, oid `67019032962`, tid `819982621191582`; position 0.00052 |
| Kill switch | `--engage --apply` cancelled the stop; venue `open_orders` → 0 |
| Reconcile | `reconciliations` id 5: all order diffs empty |
| Flatten | remaining position sold; 0.00001 dust closed reduce-only |
| Final | **positions `[]`, open orders `0`**, account flat |

Reconciliation was also extended to diff **positions**, not only orders (an order-clean run had
hidden a local 0.00001 dust against a flat venue); `--adopt-positions --reason ...` is the
audited adoption path. Final reconcile: all seven diff lists empty.

Remaining unproven C4 item: a **mainnet** account read, which requires a mainnet key that is
deliberately not configured; refuse-while-locked is proven with zero keys.

### Historical note (superseded by the correction above)
### Blocker: testnet `/exchange` acks are not reflected in `/info`
Raw SDK diagnostic (bypassing app parsing), valid integer tick, $10.59 BTC IOC:

```
/exchange -> {"status":"ok","response":{"type":"order","data":{"statuses":[
  {"filled":{"totalSz":"0.00022","avgPx":"48109.0","oid":67015322317,
             "cloid":"0xcdcd…cdcd"}}]}}}
/info orderStatus (cloid and oid) -> unknownOid   at t+1s, +3s, +8s
/info userFills                  -> []            (zero fills ever)
/info clearinghouseState         -> accountValue 500.0, positions []
```

A resting GTC bid was likewise acked `{"resting":{"oid":67015352960,...}}`, but
`openOrders` stayed `[]`; the cancel was acked `"success"` with no ledger change.
No `/etc/hosts` override, no proxy, same nginx host for both endpoints. Spot→perp transfers
*do* reflect in `/info`, so the inconsistency is specific to order handling on testnet.

Conclusion: live order verification is blocked by the venue environment, not by application
code. Paper venue execution is fully proven (entry fill, venue-sized reduce-only stop,
positions, latency, kill cancel, reconciliation). Testnet evidence (address + order ids) must
be re-attempted when the venue ledger is consistent, or with a fresh testnet account.
