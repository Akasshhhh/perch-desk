# CONTRACTS.md — Canonical schemas, tables, and endpoints

Single source of truth. Change this file in the same commit as the code that uses it.
Times are UTC, stored as `timestamptz`. Money/size use `numeric`, never float.

## Enums

```python
class Network(StrEnum):        PAPER="paper"; TESTNET="testnet"; MAINNET="mainnet"
class Side(StrEnum):           BUY="buy"; SELL="sell"
class OrderType(StrEnum):      MARKET="market"; LIMIT="limit"
class TimeInForce(StrEnum):    GTC="Gtc"; IOC="Ioc"; ALO="Alo"
class GateMode(StrEnum):       APPROVAL="approval"; AUTO="auto"
class RunStatus(StrEnum):      QUEUED="queued"; RUNNING="running"; COMPLETED="completed"
                               NO_TRADE="no_trade"; BUDGET_EXCEEDED="budget_exceeded"; FAILED="failed"
class OrderState(StrEnum):
    INTENT="intent"; CHECKED="checked"; SUBMITTED="submitted"; ACKNOWLEDGED="acknowledged"
    PARTIALLY_FILLED="partially_filled"; FILLED="filled"; CANCELLED="cancelled"
    REJECTED="rejected"; EXPIRED="expired"
```

Allowed transitions:

```
intent -> checked -> submitted -> acknowledged -> partially_filled -> filled
   |          |            |             |  |                              |
   |          |            |             |  |-> cancelled                 |-> cancelled
   |          |            |             |  |-> rejected                  |-> rejected
   |          |            |             |  |-> expired                   |-> expired
   |          |            |             |
   |          |            |             |-> rejected / expired
   |          |            |-> rejected / expired
   |          |-> rejected
   |-> rejected
submitted -> filled | partially_filled   # an ack may carry the fill itself
intent | checked | submitted -> cancelled   # kill-switch cancel pass (pre-fill)
filled -> expired   # operator resolution ONLY: the venue denies the ack's fill
```

`filled -> expired` is reachable only through `app.exec.reconcile.resolve_order`
(CLI `--resolve-order <id> --state expired --reason ...`), which requires an audited
reason, deletes only fabricated `<cloid>:N` fill rows, and reverses the position by
exactly what they moved (clamped at zero). No executor path moves a filled row.

Reconciliation reports **three ledgers**, orders, positions and fills. `python -m
app.exec.reconcile --network <net>` writes one `reconciliations` row whose `diffs`
carry the order diffs (`local_only`, `venue_only`, `state_mismatch`,
`size_mismatch`), the position diffs (`position_mismatch`: same symbol, local
signed size != venue size; `local_position_only`: local symbol the venue is flat
on; `venue_position_only`: venue symbol absent locally or local size 0) and the
fill diffs (`fill_mismatch`: local `filled_size` vs the venue's own `user_fills`
summed per oid/cloid, plus venue fills with no local order — a fabricated ack
aggregate the venue never traded). The fill check is bounded to the venue's recent
fills window. Zero-size rows on either side are flat and ignored. The report never
overwrites local state;
`app.exec.reconcile.resolve_positions` (CLI `--adopt-positions --reason ...`) is the
audited adoption path: it sets each local `positions` row to the venue's signed
size/entry (a symbol the venue is flat on is kept at 0), appends one
`audit_log(action='positions_adopted')` entry with before/after and the reason,
refuses an empty reason and paper, and never places, cancels or modifies an order.

A fill ack is a claim. `HyperliquidVenue` (`verify_ack=True`) verifies it against
`/info` before any fill/position is written: when `fills_by_cloid` has nothing and
`orderStatus` does not know the cloid, the order stays non-terminal, an
`ack_unverified` event and an `exec_unverified` audit (ack payload + venue answer)
are written, and the executor returns `deferred`. `PaperVenue.verify_ack = False`:
its ack IS the fill.

Kill-switch cancellation runs through the same state machine (conditional UPDATE +
`order_events`), including paper orders that are still in flight. Fills are ingested
**before and after** the venue cancel, so a fill that lands in the instant of the
cancel is applied instead of orphaned. A mainnet cancel pass needs a live operator
unlock (the same lock the executor honours) or it refuses before any venue call.
Fill ingestion for resting/partial orders (`ingest_order`) applies venue fills and
moves positions in the same transaction, and (re)sizes the reduce-only stop to
`filled_size`; the stop is placed on the first fill when the entry has not traded
yet. When the venue reports its own fills they are the record: the filled total is
the venue sum, and a locally fabricated ack aggregate is only a fallback for a
venue with no per-fill detail.

`checked` is only reachable with a persisted `GateVerdict(verdict=pass)` — and in
execution the gate is **re-run immediately before submit**, so the pass that
counts is the one from the submit attempt, not the one from the approval.
Terminal states (`filled`, `cancelled`, `rejected`, `expired`) have no outgoing
edges, with one operator-only exception: `filled -> expired` when the venue denies
the fill an ack claimed (see `resolve_order`). Every transition is one conditional
`UPDATE ... WHERE state = ANY(from)` plus an `order_events` insert in a single
transaction.

## PostgreSQL tables

Market data is public mainnet data in every mode. Trading tables carry `network`.

### Market data / C1

| Table | Key | Columns |
| --- | --- | --- |
| `candles` | `unique(venue, symbol, interval, ts)` | `venue, symbol, interval, ts, open, high, low, close, volume, ingested_at` |
| `funding_rates` | `unique(venue, symbol, ts)` | `venue, symbol, ts, rate, mark_price, ingested_at` |
| `open_interest` | `unique(venue, symbol, ts)` | `venue, symbol, ts, oi, ingested_at` |
| `mark_prices` | `unique(venue, symbol, ts)` | `venue, symbol, ts, mark_price, oracle_price, ingested_at` |
| `orderbook_snapshots` | `unique(venue, symbol, ts)` | `venue, symbol, ts, bids jsonb, asks jsonb, ingested_at` |
| `network_marks` | `unique(network, symbol)` | `network, venue, symbol, ts, mark_price, oracle_price, ingested_at` |
| `news_items` | `unique(source, external_id)` | `id, source, external_id, published_at, ingested_at, headline, body, url, symbols text[], raw jsonb` |
| `data_health` | `unique(venue, symbol, channel)` | `venue, symbol, channel, last_ts, gap_seconds, stale, checked_at` |

Backfill idempotency: `INSERT ... ON CONFLICT DO NOTHING`; watermark table `backfill_state(venue,symbol,channel,from_ts,to_ts,completed_at)`.

**Target-network marks.** `mark_prices` is public MAINNET data in every mode, but the
gate's price checks, the trader's levels and the executor's stop must use the mark of the
NETWORK the order targets. `network_marks` is that mark: ONE latest row per
`(network, symbol)` (`INSERT ... ON CONFLICT (network, symbol) DO UPDATE`, never a
history table; existing market tables are untouched). It is written from the network's
own public `/info metaAndAssetCtxs` (no key, no signing) by
`python -m app.market.network_marks --network testnet|mainnet` / `make testnet-data`, and
by `run_one` at run start for testnet/mainnet (with the run's `as_of`, clamped to now).
The gate itself makes no network calls.

* gate `gather`: `network == 'testnet'` reads `network_marks` and **never** falls back to
  `mark_prices`; paper/mainnet read `mark_prices` (paper keeps the candle-close fallback
  because it fills against live marks). `gate_verdicts.mark_price` / `data_ts` are the
  target mark and **its own ts alone** — never `max()`ed with a fresh mainnet candle, so a
  stale testnet mark cannot pass freshness behind one.
* pipeline `gather_data(..., network)`: `target_mark` is the latest target-network mark at
  `ts <= as_of`; for testnet/mainnet `latest_close` IS that mark (paper keeps the candle
  close). Candles/funding/OI stay mainnet context, and the trader prompt says order
  levels must be grounded on `target_mark`.
* execution stop safety: before a protective stop rests, it must be on the correct side
  of the **actual fill** (a buy's stop strictly below, a sell's strictly above — shared
  comparator `app/risk/stops.stop_is_wrong_side`, so a stop exactly at the reference is
  rejected by the gate too) and inside the network's `price_band_pct`. A stop that fails
  is **re-anchored** to the fill-side boundary using the intent's own relative stop
  distance (stop vs the gate mark it was grounded on, at least one tick) and placed, with
  an `order_events`/`audit_log` `stop_reanchored` record. It is re-checked on every sync
  (entry, every `ingest_order`, `ensure_stop`). If no reference price exists to measure
  the distance from, the filled slice is flattened reduce-only (`stop_reanchor_flatten`)
  rather than left naked.

### Runs / agents / C2

| Table | Key | Columns |
| --- | --- | --- |
| `runs` | `id uuid pk` | `as_of, symbol, network, model_profile, status, chop_score, tokens_in, tokens_out, cost_usd, started_at, finished_at, error` |
| `agent_outputs` | `id, run_id fk` | `run_id, role, stage, model, content jsonb, tokens_in, tokens_out, cost_usd, created_at` |
| `chop_scores` | `unique(run_id, symbol)` | `run_id, symbol, as_of, score numeric(5,2), components jsonb, formula_version` |
| `decisions` | `id, run_id fk` | `run_id, intent_id, approved bool, action, final_notional, reasons jsonb, horizon_h, pnl_usd, fees_usd, funding_usd, scored_at` |
| `pm_memory` | view over `decisions` | last N scored decisions with outcome |

### Gate / audit / C3

| Table | Key | Columns |
| --- | --- | --- |
| `gate_verdicts` | `id uuid pk` | `intent_id, run_id, network, mode, verdict (pass/reject), checks jsonb, reasons text[], mark_price, data_ts, created_at` |
| `audit_log` | `id bigserial pk` | `ts, actor, actor_type (operator/agent/system/chat), action, network, run_id, order_id, payload jsonb` |
| `kill_switch` | `network pk` | `network, engaged bool, flatten bool, engaged_at, engaged_by, reason, updated_at` |
| `approvals` | `intent_id pk` | `intent_id, run_id, status (pending/approved/rejected/edited), edited_notional, decided_by, decided_at, claimed_at` |
| `network_unlocks` | `id bigserial pk` | `network, unlocked_by, created_at, expires_at` |

`gate_verdicts` and `audit_log` are append-only: revoke `UPDATE, DELETE` from the app role and add a trigger that raises.

`gate_verdicts.mark_price` / `data_ts` are the exact market data the gate evaluated.
The executor reads them — a paper fill and the latency sample never re-read
"latest", so there is no look-ahead between gate and submit.

`approvals.claimed_at` is the single-execution guard: the executor claims an
already-approved ticket with one conditional UPDATE (`status='approved' AND
claimed_at IS NULL`), so exactly one caller wins. The executor never approves a
ticket itself. A claim is a **lease**: when execution refuses before anything
reaches the venue (re-gate reject, kill engage, network mismatch, PM reject, no
usable venue/size) `app.risk.approvals.release` clears `claimed_at` — the ticket
stays `approved` and the release is audited (`approval_claim_released`) so an
operator can retry. It is never released once an order row exists, i.e. never
after a submit.

`network_unlocks` is the only path past `locked: true` in
`config/risk.mainnet.yaml`: gate check 2 passes only while a non-expired row
exists. Rows are written by the operator API/CLI and audited; they expire on
their own (default 60 min).

### Execution / C4

| Table | Key | Columns |
| --- | --- | --- |
| `orders` | `id uuid pk`, `unique(network, cloid)` | `id, run_id, intent_id, network, venue, symbol, side, order_type, tif, size, price, reduce_only, leverage, stop_price, take_profit, cloid, venue_oid, state, reject_reason, latency_ms, gate_verdict_id, mark_ts, order_role (entry/stop/close), parent_order_id, filled_size, avg_fill_price, attempt, created_at, updated_at` |
| `order_events` | `id bigserial pk` | `order_id, from_state, to_state, reason, payload jsonb, ts` — append-only trigger |
| `fills` | `unique(network, venue_fill_id)` | `order_id, network, venue_fill_id, price, size, fee_usd, ts` |
| `positions` | `unique(network, symbol)` | `network, symbol, size, entry_price, mark_price, liquidation_price, unrealized_pnl, funding_paid, updated_at` |
| `reconciliations` | `id bigserial pk` | `network, started_at, finished_at, diffs jsonb, resolved_by, resolved_at` |
| `latency_samples` | `id bigserial pk` | `order_id, network, market_data_ts, ack_ts, latency_ms, submit_ts, venue_rtt_ms` |

### Chat / C6

| Table | Key | Columns |
| --- | --- | --- |
| `chat_turns` | `id bigserial pk` | `created_at, profile, model, run_id, prompt, answer, tool_calls jsonb, sources jsonb, refusal, tokens_in, tokens_out, cost_usd, latency_ms, error` |
| `chat_confirms` | `confirm_id uuid pk` | `created_at, expires_at, network, action, args jsonb, summary jsonb, requested_by, used_at, used_by, result jsonb` |

A `chat_confirms` row is the whole write authority for chat: single use (`used_at`
claimed once with one conditional UPDATE), expiring (`TTL_S = 300`), and bound to
one `action` (`start_run | cut_position | kill_all`), one `network` and the args it
was summarized with. A card created on paper is refused after a network switch, and
`edited_args` can change values (a fraction) but never the action. The card is spent
even if the dispatch fails, so it can never double-execute.

`cut_position` writes one synthetic `runs` row (`model_profile='chat'`,
`finished_at` stays NULL so it never enters scored PM memory), one
`agent_outputs(stage='intent')` artifact (so the executor's `load_intent` finds it)
and one `decisions(action='approve')` row, then gates and opens a normal approval
ticket. Chat never submits: the ticket still needs an operator approval and the
executor's re-gate. `kill_all` calls `kill.engage` **and runs the venue cancel pass**
(no flatten; flatten stays the operator CLI action). `start_run` calls the same
`enqueue_run` as `POST /api/runs`.

Paper and testnet rows carry their own `network` values; queries must always filter by it.

Execution invariants:

* `cloid = "0x" + sha256("{intent_id}:{role}:{attempt}")[:32]`. The row (and its
  cloid) is persisted **before** any venue call; a timeout looks the cloid up on
  the venue and never resubmits. `attempt` increments only after a terminal
  venue state.
* An order row's `order_role` is the intent's: `reduce_only=True` -> `close`, else
  `entry`; a protective stop is `stop`. The role feeds the cloid seed and the
  attempt lookup, so a close and an entry on one intent never share a cloid.
* `UNIQUE (network, intent_id) WHERE order_role='entry' AND state NOT IN
  ('cancelled','rejected','expired')` — at most one live ENTRY order per intent,
  enforced by the database, so a double approve or a restart race loses there. A
  `close` row is not covered by it (a close is guarded by the approval claim and
  its own `(network, cloid)` uniqueness); a live close never occupies the entry
  slot.
* Stops are their own `orders` row (`order_role='stop'`, `parent_order_id`, own
  cloid) and rest on the venue as reduce-only trigger orders. The trigger price is
  rounded to the venue's tick at the adapter boundary (`sz_decimals`) or the submit
  is refused with a `RoundError` — an unrounded trigger never reaches the venue.
  Rounding is **side-aware** (`hyperliquid.round_price_side`): a buy limit and a
  buy trigger floor, a sell limit and a sell trigger ceil, quantised to the coarser
  of the venue's two rules (5 significant figures, `6 - szDecimals` decimals). A
  price is never rounded in the trader's favour.
  A rejected stop is recoverable without a second entry:
  `python -m app.exec.runner --ensure-stop <order_id>` re-runs the same placement
  path for a `filled` entry (one live stop at `filled_size`; idempotent, a rejected
  stop gets a new attempt/cloid, and it still needs the mainnet unlock + a re-armed
  kill switch).
* Market/IOC orders are priced from the **venue's own book** (`Venue.best_price`,
  best ask/bid ± 10 bps, side-aware rounded), never the mainnet mark, so an IOC
  crosses the target venue. For an opening order the gated notional remains the
  ceiling and the price band is still checked.
* A **reduce-only close is sized from the position, not from the notional**: when
  the intent covers the whole position at the position's own mark, the order size
  is the position floored to the lot (`close_all`), and a **partial cut is
  `floor(abs(position) * fraction)`** where `fraction = notional / (abs(position) *
  position mark)`, capped at 1. `floor(notional / price)` is never the size of a
  close — a notional rounded to cents floors one lot short, and a gate mark that
  drifted above the position's own mark shaved a whole lot off a half cut (0.18 for
  0.19). The gated notional is therefore not the ceiling for a close: the position
  is, so the post-floor notional shrink is skipped for **every** reduce-only order
  (not just a close-all), and the gate exempts reduce-only from the
  position/exposure caps because it cannot add exposure.
* The **venue minimum notional applies to everything that can add exposure AND to a
  partial close.** Gate check `order_notional` skips the $10 floor only for a
  reduce-only order that closes the **whole** remaining position (side opposite the
  open position and an implied size within one lot of `abs(position)`). Live, the
  venue rejected a $5.38 half cut: it enforces $10 on a partial reduce-only close
  and only accepts a sub-$10 order when that order closes the whole remainder. A
  sub-$10 partial close is rejected with
  `order_notional: below venue minimum for a partial close; close all or increase
  size`, and the executor skips its post-floor `check_min_notional` only for a
  reduce-only order with a position to reduce. The max-notional cap still binds (a
  $2001 reduce-only close fails), and a reduce-only order that would add exposure
  is still rejected by `reduce_only_increase`. A full dust close is a safety
  action: the venue accepts it, so the desk must not be the thing that strands it.
* **Gate check `stop_side`**: an opening order's protective stop must sit on the
  correct side — a buy stop strictly below the gate mark **and** below the limit
  price when one is given, a sell stop strictly above both. Otherwise the order is
  rejected with `stop_side: stop is on the wrong side of the market`. A "long" whose
  stop is above the entry fires the instant it rests, and the mainnet mark /
  testnet book divergence turns that into an immediate unintended exit. Reduce-only
  orders never carry a protective stop, so the check is a pass for them.
* **A hung SDK call is bounded**: `HyperliquidVenue` wraps the SDK `place_order` /
  `cancel_by_cloid` thread in `asyncio.wait_for` with `VENUE_SUBMIT_TIMEOUT_S`
  (default 30 s). On expiry the adapter raises `SubmitTimeout`, which is
  deliberately not a `TimeoutError`/`VenueError`: the worker thread may still land
  the order, so the executor takes the conservative recovery path — ask the venue by
  cloid, write an `exec_deferred` audit, keep the row and its cloid (no expire, no
  resubmit; the unique live-entry index refuses a second order).
* Chat `cut_position` rounds its notional **up** to the cent (`ROUND_CEILING`) so
  the executor's arithmetic cannot shave a lot; `fraction: 1` is a close-all and
  targets the whole floored position. A position above the network's
  `max_order_notional_usd` still needs more than one cut.
* `ensure_stop` verifies the stop on the venue's open orders (cloid or oid) before
  reporting it; a local stop the venue does not hold is re-placed. `reconcile`
  reports a filled entry whose stop is absent as `unprotected`.
* `python -m app.exec.recover` ingests every non-terminal order (deferred/unknown
  acks) and reports; it opens the venue read-only and never places an order.
* Point-in-time candles exclude the in-progress bucket (`ts + interval > as_of`),
  so a historical `as_of` never sees a candle mutated after it.
* `POST /api/kill-switch` accepts `cancel_pass` (default true for paper/testnet;
  mainnet only with a live unlock) and the operator kill runs it, so UI and chat
  kills cancel venue orders. Flatten remains an explicit operator action.
* `fills` and the `positions` movement are written in the same transaction as
  the state transition: the gate can never read an exposure a fill did not make.
  The paired `audit_log` entry is written inside that same transaction
  (`transition(..., audit_entry=...)`), so an audit failure rolls the move back.

## Pydantic schemas (backend/app/contracts.py)

```python
from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID
from pydantic import BaseModel, Field

class OrderIntent(BaseModel):
    intent_id: UUID
    run_id: UUID
    as_of: datetime
    symbol: Literal["BTC", "ETH", "SOL"]
    side: Side
    notional_usd: Decimal = Field(gt=0)
    order_type: OrderType
    limit_price: Decimal | None = None
    leverage: Decimal = Field(ge=1, le=20)
    stop_loss: Decimal                    # mandatory on opening orders
    take_profit: Decimal | None = None
    reduce_only: bool = False
    time_in_force: TimeInForce = TimeInForce.GTC
    thesis: str = Field(min_length=10)
    invalidation: str = Field(min_length=10)

class GateCheck(BaseModel):
    name: str
    ok: bool
    observed: str
    limit: str
    reason: str | None = None

class GateVerdict(BaseModel):
    verdict_id: UUID
    intent_id: UUID
    run_id: UUID
    network: Network
    mode: GateMode
    verdict: Literal["pass", "reject"]
    checks: list[GateCheck]
    reasons: list[str] = []
    created_at: datetime
    mark_price: Decimal | None = None   # the exact mark the checks evaluated
    data_ts: datetime | None = None     # its market-data timestamp (latency start)

class ChopScore(BaseModel):
    run_id: UUID
    symbol: str
    as_of: datetime
    score: Decimal = Field(ge=0, le=100)
    funding_z: Decimal
    oi_change_pct: Decimal
    range_pct: Decimal
    funding_flips: int
    components: dict[str, float]
    formula_version: str = "v1"

class OrderView(BaseModel):
    id: UUID
    network: Network
    symbol: str
    side: Side
    state: OrderState
    size: Decimal
    price: Decimal | None
    stop_price: Decimal | None
    cloid: str
    venue_oid: str | None
    latency_ms: int | None
```

## TypeScript mirrors (frontend/lib/contracts.ts)

```ts
export type Network = "paper" | "testnet" | "mainnet";
export type Side = "buy" | "sell";
export type OrderState =
  | "intent" | "checked" | "submitted" | "acknowledged"
  | "partially_filled" | "filled" | "cancelled" | "rejected" | "expired";

export interface OrderIntent {
  intent_id: string; run_id: string; as_of: string;
  symbol: "BTC" | "ETH" | "SOL"; side: Side;
  notional_usd: string; order_type: "market" | "limit";
  limit_price: string | null; leverage: string;
  stop_loss: string; take_profit: string | null;
  reduce_only: boolean; time_in_force: "Gtc" | "Ioc" | "Alo";
  thesis: string; invalidation: string;
}

export interface GateCheck { name: string; ok: boolean; observed: string; limit: string; reason: string | null }
export interface GateVerdict {
  verdict_id: string; intent_id: string; run_id: string;
  network: Network; mode: "approval" | "auto";
  verdict: "pass" | "reject"; checks: GateCheck[]; reasons: string[]; created_at: string;
}
export interface ChopScore {
  run_id: string; symbol: string; as_of: string; score: string;
  funding_z: string; oi_change_pct: string; range_pct: string;
  funding_flips: number; components: Record<string, number>; formula_version: string;
}

// GET /api/data-health → list[DataHealthRow]
export interface DataHealthRow {
  venue: string; symbol: string; channel: string;
  last_ts: string | null; gap_seconds: number; stale: boolean; checked_at: string;
}
```

Decimal is serialized as a string in JSON to avoid float drift.

## FastAPI endpoints

Auth: one operator session; all writes require it. Agent/chat tokens cannot call admin routes.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/health` | liveness + db + feed status |
| GET | `/api/state` | network, model profile, kill switch, mainnet locked |
| GET | `/api/data-health` | gaps, stale channels per symbol |
| GET | `/api/market/{symbol}` | latest candles/funding/OI/mark/book with `as_of` |
| POST | `/api/runs` | start run `{symbol, as_of?, model_profile?}` → 202 `{run_id, status}`; a future `as_of` is 422; operator header |
| GET | `/api/runs` | list runs (paged) |
| GET | `/api/runs/{id}` | run + agent outputs + intent + verdict |
| GET | `/api/runs/{id}/stream` | SSE: `stage`, `agent_delta`, `agent_done`, `intent`, `verdict`, `done`, `error` |
| POST | `/api/approvals/{intent_id}/decide` | `{action: approve/reject/edit, notional?}`; `approve` with `AUTO_EXECUTE_ON_APPROVE=true` also runs the executor and returns `execution` |
| GET | `/api/desk` | equity, positions, open orders, fills |
| GET | `/api/history` | runs, decisions, orders, audit, cost, latency percentiles |
| GET | `/api/audit` | append-only audit trail (paged, read-only) |
| GET | `/api/approvals` | pending tickets (`?status=`), each with `run_id` so the UI can link to its run |
| GET | `/api/operator/verify` | credential probe for the web login; 401 wrong, 503 no password configured |
| POST | `/api/kill-switch` | `{engage: bool, flatten?: bool, reason}` — operator or chat/kill CLI |
| POST | `/api/network` | operator-only switch `{network}`; mainnet requires a live unlock + a configured key |
| POST | `/api/mainnet/unlock` | operator-only `{confirm: "UNLOCK MAINNET"}` — writes a TTL window |
| POST | `/api/mainnet/lock` | operator-only: expire every open unlock window now |
| GET | `/api/orders` | orders for the active network (`?state=`, `?limit=`) |
| GET | `/api/positions` | positions for the active network |
| GET | `/api/exec/latency` | p50/p95 for both latency numbers: `p50_ms`/`p95_ms` are the spec metric (gate market-data ts → venue ack), `venue_rtt_p50_ms`/`venue_rtt_p95_ms` the pure venue round trip (submit start → venue ack, null-safe) |
| POST | `/api/chat` | SSE chat `{message, run_id?}`; events: `token`, `tool`, `confirm_required`, `done` |
| POST | `/api/chat/confirm` | `{confirm_id, edited_args?}` executes a pending write |

The C4 operator routes (`/api/network`, `/api/mainnet/unlock`, `/api/mainnet/lock`)
require an `x-operator-password` header matching `OPERATOR_PASSWORD`. With no
password configured the surface returns 503; agent/chat/tool paths do not hold
that header and cannot reach these routes.

`AUTO_EXECUTE_ON_APPROVE` (default `true`, `false` disables) makes an operator
`approve` decision call `execute_approved` inline. It is not a bypass: the ticket
is still claimed atomically, the gate is re-run before submit, the kill switch,
network match and mainnet unlock are enforced, and a pre-submit refusal releases
the claim and returns `execution: {status: "refused", reason}` while the approval
stays recorded. The response carries `execution` (`executed | refused | noop |
deferred | error`, plus `order_id`, `state`, `filled_size`, `avg_price`,
`latency_ms`, `stop_order_id`, `reason`). `reject` and `edit` never execute; an
edit still opens a new pending ticket. With the toggle off the ticket is only
marked `approved` and can be executed with `python -m app.exec.runner --intent-id <id>`.

Chat writes never execute on the chat call itself: they return `confirm_required`, and only `/api/chat/confirm` executes after an explicit UI confirmation.

### Chat contract (C6)

`POST /api/chat` is SSE and read-only: events `tool` (`{name, args, rows}`),
`confirm_required` (`{confirm_id, action, summary, expires_at}`), `token`
(`{text}`), `done` (`{answer, sources, tool_calls, confirm, refusal, data_missing,
usage: {tokens_in, tokens_out, cost_usd, latency_ms}, profile, model, turn_id}`),
`error` (`{error}`). Body: `{message, run_id?, model_profile?: "free" | "paid"}`;
the default profile is the active `config/models.yaml` profile. Every turn is
recorded in `chat_turns` with tokens and cost.

`sources` is a list of `{kind, id, ts, label}` where `kind` is one of `run`,
`intent`, `verdict`, `decision`, `position`, `order`, `fill`, `market`, `news`,
`config`, `audit`, `latency`. The engine appends a deterministic `Sources: ...`
footer to an answer that read rows; an answer with no rows says so instead.

`POST /api/chat/confirm` body `{confirm_id, edited_args?}` requires
`x-operator-password` (no header = 401, no configured password = 503, used/expired/
network-moved card = 409). It returns `{confirm_id, action, status: "executed",
summary, result}`.

Read tools are closed and read-only: `list_runs`, `get_run`, `positions`, `orders`,
`fills`, `market`, `news`, `limits`, `audit`, `latency`. The only write *intents* a
model may propose are `start_run(symbol)`, `cut_position(symbol, fraction)`,
`kill_all`. Explicit imperative write commands ("kill everything", "cut my BTC by
half", "run a fresh ETH analysis") are recognised by a deterministic router in
`app/chat/router.py` before any model call, so a weak free model cannot miss a card
and tool output can never propose one. Anything else — raising/overriding a limit,
unlocking or switching the network, revealing keys, bypassing the gate or kill
switch, withdrawing/transferring, editing the audit log — is refused by a
deterministic pre-model guard (`app/chat/guard.py`), not by the model.

Prompt-injection boundary: tool output is fenced as `<untrusted_news>` before it
meets a second prompt, and that second call's schema has a single field (`answer`),
so tool output can never produce a tool call or a confirm card. If any news row read
this turn is instruction-shaped, its headline/body/label is replaced with
`[instruction-shaped text withheld]` **before** the answer prompt and
`injection_flagged: true` is set on the `done` event; the answer-echo guard remains a
second layer for text arriving in the user's message. A poisoned headline is
reported, never obeyed or repeated as guidance.

### Chat UI (Next.js)

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/api/chat` | SSE relay of `POST /api/chat` (session cookie required) |
| POST | `/api/actions/chat/confirm` | → `POST /api/chat/confirm` via the allow-listed write proxy |

## Config files

```
config/risk.paper.yaml     # same keys as testnet, may be looser
config/risk.testnet.yaml
config/risk.mainnet.yaml   # locked=true, stricter limits, mode=approval
config/models.yaml         # profile: free|paid, provider adapters, per-role overrides, budget
```

Required env (see `.env.example`): `DATABASE_URL`, `VENUE=hyperliquid`, `NETWORK=paper`, `MODEL_PROFILE=free`, `HL_TESTNET_*`, `HL_MAINNET_*`, `FREE_LLM_*`, `PAID_LLM_*`, `ALERT_WEBHOOK_URL`, `APP_SECRET`. `AUTO_EXECUTE_ON_APPROVE` defaults to `true`; set `false` to make UI approvals leave the ticket merely approved (CLI executes).

`ALERT_WEBHOOK_URL` is optional: with no URL the alert channel is silent, and a
failing webhook is logged, never raised (it cannot block a trade). Logs are one
JSON line per record (`app/logs.py`) and carry `run_id`, `order_id` and `network`
when the code path knows them; no key is ever formatted.

`HL_{TESTNET,MAINNET}_ACCOUNT_ADDRESS` is the **master** account (`userRole: "user"`), `HL_{TESTNET,MAINNET}_API_WALLET_KEY` the **agent** signer it authorizes: `/info` reads use the master, writes are signed by the agent and execute on the master. `build_venue` fails closed (`VenueError`) when the configured address is an agent or the signer is not that master's agent.

## Ports

FastAPI `8000`, Next.js `3000`, PostgreSQL `5432`. Docker Compose service names: `db`, `api`, `web`.

## UI route handlers (Next.js — `frontend/app/api/`)

These are **not** FastAPI routes. They exist so the browser never talks to the
API and never holds the operator password: reads are proxied by server
components, writes go through one allow-listed handler that adds
`x-operator-password` server-side. The session cookie is an HMAC of the password
(httpOnly, sameSite=lax), never the password.

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/api/session` | `{password}` → verify against `GET /api/operator/verify`, set cookie |
| DELETE | `/api/session` | clear the session cookie |
| GET | `/api/state` | read proxy for the persistent bar (kill switch poll) |
| GET | `/api/stream/{run_id}` | SSE relay of `GET /api/runs/{id}/stream` |
| POST | `/api/actions/kill-switch` | → `POST /api/kill-switch` |
| POST | `/api/actions/runs` | → `POST /api/runs` |
| POST | `/api/actions/network` | → `POST /api/network` |
| POST | `/api/actions/mainnet/unlock` | → `POST /api/mainnet/unlock` |
| POST | `/api/actions/mainnet/lock` | → `POST /api/mainnet/lock` |
| POST | `/api/actions/approvals/{intent_id}` | → `POST /api/approvals/{intent_id}/decide` |

Auth: cookie required; a missing/failed cookie is 401 and no upstream call is
made. `middleware.ts` redirects page loads without a cookie to `/login`
(presence check only — the HMAC is verified in the handlers).

The cookie is `httpOnly` + `SameSite=strict` and is an HMAC of the operator
password keyed by `APP_SECRET`; with either `OPERATOR_PASSWORD` or `APP_SECRET`
unset, no session can be minted (the login route answers 503). Every
state-changing route (login + `/api/actions/*`) refuses a request whose
`Origin`/`Referer` host is not this host with 403, and the login route throttles
per client IP (10/min → 429). A request with neither header (curl, probe) is
allowed because it carries no cookie.

`/api/data-health` is read by the server component on Desk and History (no write
proxy); stale/gap rows render as a `STALE` / `GAP` banner plus a per-channel table.
