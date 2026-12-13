# DECISIONS.md

## Architecture

```
Hyperliquid REST/WS ──┐                    ┌─ paper venue (no keys)
Cointelegraph RSS ────┤→ PostgreSQL ──┐    ├─ testnet (agent signer)
                      │  (point-in-  │    └─ mainnet (locked by default)
                      │   time rows) │              ▲
                      └──────────────┘              │
                                             ┌──────┴───────┐
 as_of tools ─→ LangGraph: 3 analysts ‖ → bull/bear debate → judge
              → trader (OrderIntent) → 3-stance risk debate → PM
              → deterministic gate (12 checks, zero LLM)
              → approval ticket ─→ executor ─→ venue adapter
              → fills/positions ← reconcile ← venue /info
```

Every read is `as_of`-filtered in SQL. Every order carries `network`, `cloid`, and a
persisted state-machine history. The gate re-runs immediately before submit, and the
executor only proceeds on that fresh pass.

## Departures from the reference design

1. **Chop score v2 is term-clipped.** v1 let one extreme component saturate at 100, so every
   live run said "no trade". v2 clips each term to its weight; MAX now requires all four
   components to be extreme. Deterministic Python, stored per run with components.
2. **The intent is an `agent_outputs(stage='intent')` row**, not a separate table. It keeps
   the frozen C2/C3 contract without a schema change; the gate reads the newest of
   `intent | intent_resized | intent_edited`.
3. **One live ENTRY per intent is a database constraint**, not application logic. The
   approval claim is one conditional `UPDATE`; a double approve or restart race loses there.
4. **Re-gate before submit**, not just at approval time. A kill switch engaged or data that
   went stale between approval and execution cannot be bypassed.
5. **A fill ack is a claim.** `verify_ack` requires `orderStatus` or `fills_by_cloid`; a
   contradiction writes an `ack_unverified` event and leaves the order non-terminal.
6. **Reconciliation diffs orders *and* positions**, and never overwrites; adoption is an
   audited operator CLI (`--adopt-positions`).

## Trade-offs

- **No migration framework.** `schema.sql` is applied idempotently at startup. Fast for a
  sprint; destructive schema changes need a hand-written migration.
- **`settings.network` is process-global.** Run one uvicorn worker; `/api/network` is not
  concurrency-safe across workers.
- **One shared operator password** (C5 adds a session cookie). No per-user roles yet; the
  role model is described in C5/DECISIONS as viewer/trader/admin.
- **OI history is not backfilled** (the venue exposes no historical OI). The chop OI term is
  zero until the live feed accumulates samples; funding/range/flips still drive the score.
- **Free LLM via an OpenAI-compatible adapter** (Ollama locally, any hosted free tier). The
  same interface serves paid; per-role overrides are config, not code.

## Definition of the chop score (C2)

```
chop = clamp(0, 100,
  30 * min(|funding_z| / 3, 1)      # latest funding vs 30d deduped series
+ 30 * min(|oi_change_pct| / 0.10, 1)  # 24h OI change
+ 20 * min(range_pct / 0.06, 1)     # 24h high-low / open
+ 20 * min(funding_flips / 4, 1))   # 7d sign flips
```

Stored with `formula_version`, components, and `as_of`. Agents interpret it; they never
compute it. Intra-hour duplicate funding rows from the live ctx feed are deduped first.

## Live integration log — real venue bugs found and fixed

Every entry was found against the real testnet, fixed at the root, and is now guarded by a
regression test. This is the hardening record, not churn.

| # | Symptom (live) | Root cause | Fix | Guarding test |
|---|---|---|---|---|
| 1 | Entry crashed before signing | cloid passed as `str`; SDK calls `.to_raw()` | `098e625` typed `Cloid` | `test_sdk_cloid_is_typed_and_the_coin_reaches_cancel` |
| 2 | Cancel would fail | cancel omitted the coin (asset lookup) | `098e625` | same test (asserts coin reaches `cancel_by_cloid`) |
| 3 | Trigger stop never reached venue | `triggerPx` as `str`; SDK `float_to_wire` raises | `6b42492` floats at wire | `test_sdk_wire_accepts_every_numeric_we_hand_it` |
| 4 | Close would increase exposure | `reduce_only` not forwarded to venue | `50dfa68` | `test_reduce_only_reaches_the_venue_bound_order` |
| 5 | Real fill treated as a lie | ack trusted/refused without venue corroboration | `e9324f3` `verify_ack` | `test_a_fill_ack_the_venue_denies_is_never_written`, `…confirms_is_still_recorded` |
| 6 | Real fill read `ack_unverified` | `/info orderStatus` is nested; read flat | `7b9b0e5` one parser | `test_live_nested_filled_status_verifies_the_ack_and_places_the_stop`, `test_parse_order_status_accepts_the_live_nested_and_legacy_flat_shapes` |
| 7 | Leverage ignored (20x not 1x) | executor never sent intent leverage | `c797ce1` | `test_opening_order_sets_the_intent_leverage_and_a_reduce_never_does` |
| 8 | Protective stop rejected | raw `47235.02` trigger on a 1-decimal asset | `fe4f39e` rounded at boundary | `test_stop_trigger_is_rounded_to_the_venue_tick`, `test_an_unrounded_trigger_never_reaches_the_sdk` |
| 9 | Local position double-counted fills | ack aggregate + venue tids both written | `a19f2f3`, `d22f1bb` single ledger | `test_partial_ack_then_fill_feed_never_double_counts` |
| 10 | Outage expired a live order | lookup exception treated as "unknown" | `adeb346` deferred vs unknown | `test_lookup_failure_never_expires_and_keeps_the_cloid` |
| 11 | Kill could orphan a partial fill | cancel ran before fill ingestion | `5a6408b` ingest → cancel | `test_kill_cancel_ingests_the_partial_fill_before_cancelling` |
| 12 | Reconcile hid a position diff | only orders were compared | `a2d9c83` both ledgers | `test_reconcile_reports_position_diffs_not_just_orders` |
| 13 | Testnet stop fired on placement; gate band used the mainnet mark | gate/levels priced off the wrong network | `53d1150`..`74ed939` target marks + fill-side re-anchor | `test_gate_reads_target_network_mark`, `test_stop_wrong_side_after_fill_is_reanchored_not_naked` |

**Retraction (kept visible on purpose):** we first reported "the testnet venue is
inconsistent". That was wrong. The configured account address was the **API agent**, not its
**master**; agent-signed orders execute on the master while `/info` reads used the agent and
returned empty data. Corrected with a fail-closed identity guard (`36a8abf`) and documented in
`docs/TEST-REPORT-2026-12-12.md`. The venue was consistent throughout.

## Cuts (deliberate, stated)

- No stretch goals until all six core requirements are demoable.
- No mainnet order; mainnet stays locked and is tested by refusal, not by trading.
- No chat panel until C6; no confirm-card until the chat writes exist.
- OI history and honest latency percentiles wait for a continuously running live feed.

## C5 — web app decisions

- **One operator role, one credential.** No per-user accounts: the operator password
  is checked by FastAPI, the web stores an HMAC of it in an httpOnly cookie, and
  every write route handler adds `x-operator-password` server-side. Roles are
  documented here rather than built: a real deployment puts SSO in front of both.
- **Browser never calls FastAPI.** Server components read; Next route handlers write.
  No CORS change, no credential on the client, no `NEXT_PUBLIC_*` secrets anywhere.
- **The run stream is a DB poller,** not an in-process bus: replay works after a
  restart and from any worker, at the cost of stage-level (not token-level) deltas.
- **The gate is shown verbatim.** Every check renders observed/limit/reason; the edit
  path says "re-gates" and can never claim a limit was raised.

## What must be true before unlocking mainnet with real size

1. Testnet round trip repeated cleanly: open with stop, partial close, kill, restart reconcile.
2. Independent review of the gate, kill switch, and unlock path with zero open findings.
3. Mainnet key is a **separate** agent wallet (never testnet + mainnet loaded together).
4. Mainnet limits stricter than testnet and verified by the same per-limit tests.
5. Approval mode on, operator password set, unlock TTL short, kill switch tested live.
6. Alert channel live; reconciliation clean; no local-only orders or positions.
7. A human operator walks the demo run end to end before any size increase.

## Where AI helped and where it was wrong

- **Helped:** scaffolding, contract-first schemas, exhaustive offline tests, the live-debug loop.
- **Wrong:** it initially blamed the venue instead of checking account identity; it mocked the
  `orderStatus` response in the flat shape, hiding a live bug; it generated a stop trigger
  from an unrounded price. Each was caught by a live check and turned into a regression test.
- **Rule that emerged:** never declare a venue integration done from mocks; capture one real
  wire exchange as a fixture before writing the adapter tests.
