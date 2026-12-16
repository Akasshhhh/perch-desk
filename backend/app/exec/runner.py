"""`execute_approved(pool, intent_id)` — the only path from an approved intent to a
venue order.

Order of operations (each one refuses rather than guesses):

1. atomically claim the intent's single execution slot (`approvals.claim`) and
   re-read the ticket: a decision that landed after the claim wins;
2. load the authoritative intent (operator edits win over PM resizes);
3. **re-gate now** — a ticket approved minutes ago is not a licence to trade on
   stale data, a raised kill switch, or a locked network (B3);
4. refuse a PM-rejected decision (B6) and any run/verdict network mismatch (B2);
5. build a venue for the ACTIVE network only (mainnet with no key never builds);
6. round to venue rules: a reduce-only order sizes from the POSITION (a flatten is
   the whole floored position, never a re-derived fraction of it) and is exempt
   from the venue minimum and the gated-notional shrink, because it cannot add
   exposure; an opening order re-checks the minimum AFTER the floor (B13) and the
   gated notional is its hard ceiling — no slippage wrapper;
7. run the state machine: intent -> checked -> submitted -> ack; one conditional
   UPDATE + event per move; the fill and the position land in the same tx (B8);
8. re-read the kill switch and the mainnet unlock window immediately before the
   send: an engage that lands mid-flight rejects the row, never sends it;
9. place the protective stop sized to what actually filled, as a venue-resident
   reduce-only trigger order (a pending stop if nothing filled yet);
10. record latency from the gate's market-data timestamp to the venue ack;
11. a fill ack is a CLAIM: a venue that does not know the order (and has no fills
    for its cloid) leaves the row non-terminal with an `ack_unverified` record and
    no fill or position written — the live phantom long this guards against.

A timeout is never a resubmit: the order is looked up by cloid AND its fills first
(B5), and only a venue that ANSWERS "no such order, no fills" lets the row expire —
a lookup that could not be made leaves the row live so the retry reuses its cloid.
"""
import asyncio
import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

import asyncpg

from app import alerts, logs
from app.config import settings
from app.contracts import GateMode, OrderIntent
from app.exec import orders as om
from app.exec.hyperliquid import RoundError, check_min_notional, parse_order_status
from app.exec.hyperliquid import round_price as _rp
from app.exec.hyperliquid import round_price_side as _rps
from app.exec.hyperliquid import round_size as _rs
from app.exec.hyperliquid import venue_tick as _vt
from app.exec.reconcile import _dec, venue_open_keys  # numeric normaliser, open-order keys
from app.exec.venue import SubmitTimeout, Venue, VenueAck, VenueError, VenueOrder, build_venue
from app.risk import approvals
from app.risk.audit import audit
from app.risk.gate import gate
from app.risk.kill import is_engaged
from app.risk.limits import load_limits
from app.risk.stops import stop_is_wrong_side
from app.risk.unlock import is_unlocked

log = logging.getLogger("exec")

# Venue orderStatus -> local state. Anything that is still working maps to
# `acknowledged`; the fills feed is what decides filled/partial, never the status.
VENUE_STATUS = {
    "filled": "filled",
    "canceled": "cancelled",
    "cancelled": "cancelled",
    "margincanceled": "cancelled",
    "rejected": "rejected",
    "open": "acknowledged",
    "triggered": "acknowledged",
}


class ExecRefused(RuntimeError):
    """The executor declined to submit. Nothing reached the venue."""

    def __init__(self, reason: str, verdict: dict | None = None):
        super().__init__(reason)
        self.reason = reason
        self.verdict = verdict


@dataclass
class ExecResult:
    status: str                       # executed | refused | noop
    order_id: UUID | None = None
    state: str | None = None
    reason: str | None = None
    filled_size: str | None = None
    avg_price: str | None = None
    latency_ms: int | None = None
    stop_order_id: UUID | None = None
    extra: dict = field(default_factory=dict)


async def find_run_for_intent(pool: asyncpg.Pool, intent_id: UUID) -> UUID:
    """Locate the run that owns this intent artifact (intent or operator edit)."""
    run_id = await pool.fetchval(
        """SELECT run_id FROM agent_outputs
            WHERE stage = ANY($2::text[]) AND content->>'intent_id' = $1
            ORDER BY created_at DESC LIMIT 1""", str(intent_id), list(approvals.INTENT_STAGES))
    if run_id is None:
        raise ExecRefused(f"no intent artifact for {intent_id}")
    return run_id


async def _pm_action(pool: asyncpg.Pool, run_id: UUID) -> str | None:
    return await pool.fetchval(
        "SELECT action FROM decisions WHERE run_id=$1 ORDER BY id DESC LIMIT 1", run_id)


async def _refuse(pool: asyncpg.Pool, intent_id: UUID, run_id: UUID, reason: str,
                  *, network: str) -> ExecResult:
    async with pool.acquire() as conn:
        await audit(conn, actor="executor", actor_type="system", action="exec_refused",
                    network=network, run_id=run_id,
                    payload={"intent_id": str(intent_id), "reason": reason})
    return ExecResult(status="refused", reason=reason)


async def _position_terms(pool: asyncpg.Pool, network: str,
                          symbol: str) -> tuple[Decimal, Decimal | None]:
    """(abs position size, its mark) — the size ceiling for a reduce-only order."""
    row = await pool.fetchrow(
        """SELECT size, coalesce(mark_price, entry_price) AS px FROM positions
            WHERE network=$1 AND symbol=$2""", network, symbol)
    if row is None:
        return Decimal(0), None
    px = Decimal(row["px"]) if row["px"] is not None else None
    return abs(Decimal(row["size"] or 0)), px


def _venue_order(intent: OrderIntent, sz: Decimal, cloid: str, price: Decimal, *,
                 reduce_only: bool = False, trigger: Decimal | None = None,
                 tif: str | None = None) -> VenueOrder:
    return VenueOrder(
        network=settings.network, symbol=intent.symbol, side=intent.side.value,
        size=sz, price=price, order_type=intent.order_type.value,
        tif=tif or intent.time_in_force.value, reduce_only=reduce_only, cloid=cloid,
        trigger_price=trigger,
        # A reduce-only order must never change account-wide leverage.
        leverage=None if reduce_only else intent.leverage)


async def execute_approved(pool: asyncpg.Pool, intent_id: UUID, *,
                           venue: Venue | None = None, marks: dict | None = None,
                           actor: str = "executor") -> ExecResult:
    network = settings.network
    run_id = await find_run_for_intent(pool, intent_id)
    # Every line this execution logs carries the run/network (and, once the row
    # exists, the order id).
    logs.bind(network=network, run_id=run_id)
    mode = load_limits(network).mode

    # Approval mode: an operator must have approved the ticket. The executor never
    # approves its own ticket; it only CLAIMS an already-approved one.
    if mode == GateMode.APPROVAL:
        status = await approvals.ticket_status(pool, intent_id)
        if status != "approved":
            return await _refuse(pool, intent_id, run_id, network=network,
                                 reason=f"ticket_not_approved: ticket is {status or 'missing'}")

    claimed = await approvals.claim(pool, intent_id, run_id, mode=mode, actor=actor)
    if claimed is None:
        return ExecResult(status="noop",
                          reason="execution for this intent was already claimed or decided")

    # The claim is only a lease: a decision that landed between the claim and here
    # (an edit, a reject) must win, so the ticket is re-read before anything is sized.
    ticket = await pool.fetchrow(
        "SELECT status, claimed_at FROM approvals WHERE intent_id=$1", intent_id)
    if (ticket is None or ticket["status"] != "approved" or ticket["claimed_at"] is None
            or ticket["claimed_at"].isoformat() != claimed["claimed_at"]):
        return await _refuse(pool, intent_id, run_id, network=network,
                             reason=f"ticket_changed_after_claim: ticket is "
                                    f"{ticket['status'] if ticket else 'missing'}")

    async def _stop(reason: str) -> ExecResult:
        """Refuse AFTER the claim, before anything reaches the venue.

        The claim is a lease: releasing it (ticket stays `approved`, audited) is what
        lets an operator retry a refusal — a re-gate reject, a kill engage, a network
        mismatch, a PM reject — instead of the ticket being stranded forever on a
        claimed slot. Nothing here is reachable once an order row exists, i.e. never
        after a submit.
        """
        await approvals.release(pool, intent_id, run_id=run_id, actor=actor,
                                reason=reason)
        return await _refuse(pool, intent_id, run_id, network=network, reason=reason)

    intent = await approvals.load_intent(pool, run_id)
    if intent.intent_id != intent_id:
        return await _stop(reason=f"intent {intent_id} is not the authoritative intent "
                                f"for run {run_id} (latest is {intent.intent_id})")

    # B2: the run that produced the intent must belong to the active network.
    run_network = await pool.fetchval("SELECT network FROM runs WHERE id=$1", run_id)
    if run_network != network:
        return await _stop(reason=f"network mismatch: run is {run_network}, "
                                f"executor is {network}")

    # B6: the PM rejected this size — never execute it, even in auto mode.
    pm = await _pm_action(pool, run_id)
    if pm is None:
        return await _stop(reason="no PM decision for this run")
    if pm == "reject":
        return await _stop(reason="pm_reject: the PM rejected this intent")

    # B3: re-gate immediately before submit. Kill switch and lock are re-read here.
    verdict = await gate(pool, intent, actor=actor, actor_type="system")
    if verdict.verdict != "pass":
        return await _stop(reason="regate_reject: " + "; ".join(verdict.reasons))
    if verdict.network.value != network:
        return await _stop(reason=f"verdict network {verdict.network} != active {network}")
    if await is_engaged(pool, network):
        return await _stop(reason="kill_switch engaged between claim and submit")
    if verdict.mark_price is None:
        return await _stop(reason="no mark price to size the order against")

    ref = Decimal(verdict.mark_price)
    mark_ts = verdict.data_ts

    # B11/B2: a venue is built for the ACTIVE network only; mainnet needs a live
    # operator unlock AND a configured key, otherwise building raises.
    if venue is None:
        read_only = network == "mainnet" and not await is_unlocked(pool, network)
        if read_only:
            return await _stop(reason="mainnet is locked: operator unlock required")
        marks = marks or {intent.symbol: (ref, mark_ts)}
        try:
            venue = build_venue(network, marks=marks, read_only=read_only)
        except VenueError as e:
            return await _stop(reason=f"venue_unavailable: {e}")
        except Exception as e:  # noqa: BLE001 — DNS/transport failure building the client
            log.exception("venue setup failed for %s", network)
            return await _stop(reason=f"venue_unavailable: {type(e).__name__}: {e}")

    try:
        sz_dec = await venue.sz_decimals(intent.symbol)
    except Exception as e:  # noqa: BLE001 — venue read before any order row exists
        log.exception("venue meta read failed for %s", intent.symbol)
        try:
            await venue.aclose()
        except Exception:  # noqa: BLE001 — best-effort close on a failed setup
            pass
        return await _stop(reason=f"venue_unavailable: {type(e).__name__}: {e}")
    size = _rs(intent.notional_usd / ref, sz_dec)
    # A close sizes from the POSITION and the FRACTION of it the intent asks for,
    # never from a cents-rounded notional at a drifted mark: the live dust was
    # 2x floor(0.0161 / 2) = 0.0160 leaving 0.0001, and a gate mark 0.7% above the
    # position's own mark shaved a whole lot from a half cut (0.18 for 0.19). The
    # fraction is dimensionless against the position's OWN mark (the price the
    # notional came from), so `floor(abs(pos) * fraction)` sends the slice asked for.
    close_all = False
    pos_floor = Decimal(0)
    if intent.reduce_only:
        pos, pos_mark = await _position_terms(pool, network, intent.symbol)
        pos_floor = _rs(pos, sz_dec)
        if pos_floor > 0:
            px_ref = pos_mark or ref
            frac = min(Decimal(1), intent.notional_usd / (pos * px_ref))
            close_all = frac >= 1
            size = pos_floor if close_all else min(_rs(pos * frac, sz_dec), pos_floor)
    if size <= 0:
        return await _stop(reason=f"size rounds to zero at {sz_dec} decimals")
    if intent.order_type.value == "market":
        # The gated notional is the hard ceiling: no slippage wrapper. A market
        # order goes out as an IOC limit, priced to CROSS the book: the gate mark is
        # a mainnet price, and the testnet book can sit 0.1-0.4% away, so an IOC at
        # the mark expired unfilled twice live. Best ask/bid +- 10 bps, side-aware
        # rounded (buy floors, sell ceils — never priced against us).
        best = None
        try:
            best = await venue.best_price(intent.symbol, intent.side.value)
        except Exception:  # noqa: BLE001 — no book is not a reason to skip the order
            log.exception("book lookup failed for %s; pricing at the gate mark",
                          intent.symbol)
        if best is None or best <= 0:
            px = _rp(ref, sz_dec)
        else:
            slip = Decimal("1.001") if intent.side.value == "buy" else Decimal("0.999")
            px = _rps(Decimal(best) * slip, sz_dec, side=intent.side.value)
        tif = "Ioc"
    else:
        # Side-aware at the venue boundary: a buy limit floors (never pay above the
        # gated price), a sell limit ceils (never sell below it). Half-even rounding
        # could do the opposite on a tick boundary.
        px = _rps(Decimal(intent.limit_price or ref), sz_dec, side=intent.side.value)
        tif = intent.time_in_force.value
    notional = size * px
    if notional > intent.notional_usd and not intent.reduce_only:
        # Venue tick rounding pushed the price up: shrink the size, never grow it.
        # A reduce-only order is exempt: its size is already capped at the position,
        # so it cannot add exposure and this drift cannot be a risk increase — the
        # position is the ceiling. Shrinking a cut is how dust is born (the book
        # price sits ±10 bps from the gate mark, which was a whole lot off 0.19).
        size = _rs(intent.notional_usd / px, sz_dec)
        notional = size * px
    if size <= 0 or (notional > intent.notional_usd and not intent.reduce_only):
        return await _stop(reason=f"gated_notional_ceiling: {notional} > "
                                  f"{intent.notional_usd} at {px}")
    try:
        # B13: the floor happens first, then the venue minimum is re-checked — but
        # only for an order that can ADD exposure. The venue accepts a reduce-only
        # close below the minimum; refusing one strands risk on the book.
        if not (intent.reduce_only and pos_floor > 0):
            check_min_notional(size, ref)
    except RoundError as e:
        return await _stop(reason=str(e))

    # The row's role IS the intent's: a reduce-only order is a close, everything else
    # an opening entry. It gates three things at once — the cloid seed, which attempt
    # is reused, and the one-live-entry index (entry only) — so derive it once here.
    role = "close" if intent.reduce_only else "entry"
    # A retry only gets a NEW attempt (and cloid) once the previous one is terminal.
    attempt = await om.next_attempt(pool, intent_id, role, network)
    cloid = om.derive_cloid(intent_id, role, attempt)
    # The venue must see the SAME reduce-only flag the row records, otherwise a close
    # reaches the venue as an ordinary order that can open (and flip) a position.
    vorder = _venue_order(intent, size, cloid, px, tif=tif,
                          reduce_only=intent.reduce_only)

    # Persist the row (intent->checked->submitted) BEFORE the venue call, so a
    # crash leaves a cloid the recovery scan can find.
    async with pool.acquire() as conn:
        try:
            order_id = await om.insert_order(
                conn, intent_id=intent_id, run_id=run_id, network=network,
                symbol=intent.symbol, side=intent.side.value,
                order_type=intent.order_type.value, tif=tif, size=size, price=px,
                leverage=intent.leverage, stop_price=intent.stop_loss,
                take_profit=intent.take_profit, reduce_only=intent.reduce_only,
                cloid=cloid, gate_verdict_id=verdict.verdict_id, mark_ts=mark_ts,
                order_role=role, attempt=attempt)
        except om.DuplicateOrder as e:
            return ExecResult(status="noop", reason=str(e))
    logs.bind(order_id=order_id)
    await om.transition(pool, order_id, "checked", reason="regate_pass",
                        payload={"verdict_id": str(verdict.verdict_id),
                                 "checks": len(verdict.checks)})
    await om.transition(pool, order_id, "submitted", reason="submit",
                        payload={"cloid": cloid, "size": str(size), "price": str(px),
                                 "attempt": attempt})

    # Last gate before the wire: the kill switch and the mainnet unlock window are
    # re-read HERE. An engage that lands between the pass and the send must not
    # leave a live row behind, so the row is rejected, not submitted.
    if await is_engaged(pool, network):
        await om.transition(pool, order_id, "rejected", reason="kill_switch_before_submit",
                            payload={"cloid": cloid})
        return await _stop(reason="kill_switch engaged immediately before submit; "
                              "no order was sent")
    if network == "mainnet" and not await is_unlocked(pool, network):
        await om.transition(pool, order_id, "rejected", reason="unlock_expired_before_submit",
                            payload={"cloid": cloid})
        return await _stop(reason="mainnet unlock expired immediately before submit; "
                              "no order was sent")

    try:
        submit_ts = datetime.now(tz=UTC)
        ack = await venue.submit(vorder)
        ack_ts = datetime.now(tz=UTC)
    except Exception as e:  # noqa: BLE001 — see _recover: never lose the row
        # EVERY submit failure is conservative: a transport error, a venue reject and
        # an unexpected local exception alike. Nothing here decides the order's fate
        # locally — the venue is asked by cloid, and a failure to ask keeps the row
        # non-terminal so its cloid is reused, never re-issued. Only a clean "no such
        # cloid, no fills" answer may expire it, and only for an error that proves the
        # call itself was a transport attempt; an unexpected exception — and the
        # adapter's `SubmitTimeout`, whose SDK thread may still land the order —
        # defers instead.
        return await _recover(
            pool, venue, order_id, cloid, network, run_id, intent_id, e,
            expire_when_absent=isinstance(e, (TimeoutError, OSError, VenueError)))

    result = await _settle(pool, venue, intent, order_id, cloid, ack, size, tif,
                           network, run_id, intent_id, mark_ts, ref, px,
                           submit_ts=submit_ts, ack_ts=ack_ts)

    # Protective stop: sized to what filled, resting on the venue as a reduce-only
    # trigger order; a rest that never fills records a pending stop instead. The stop
    # is re-anchored to the actual fill when the intent's price would fire on arrival.
    if (not intent.reduce_only and intent.stop_loss
            and result.state in ("acknowledged", "partially_filled", "filled")):
        stop = await _sync_stop(pool, venue, order_id, network=network, run_id=run_id)
        if stop is not None:
            if stop.reanchored:
                log.warning("protective stop re-anchored to the fill: %s", stop.reason)
            if stop.flattened:
                log.warning("position closed reduce-only, no stop to re-anchor from")
            result.stop_order_id = None if stop.flattened else stop.order_id
    return result


def _venue_truth(status: dict | None) -> tuple[str | None, str | None]:
    """(status, oid) out of an `/info orderStatus` reply. `unknownOid` -> (None, None)."""
    parsed = parse_order_status(status)
    if parsed is None:
        return None, None
    st = str(parsed["status"] or "").lower() or None
    return st, (str(parsed["oid"]) if parsed["oid"] is not None else None)


async def _venue_fills(venue: Venue, cloid: str) -> list[dict]:
    """The venue's own fills for this cloid, or [] when it has none or cannot say.

    A failure here is not an error: the caller falls back to the ack aggregate, which
    is what the state transition records in the same transaction.
    """
    try:
        return await venue.fills_by_cloid(cloid) or []
    except Exception:  # noqa: BLE001 — the ack aggregate is the fallback record
        log.exception("fill lookup failed for %s", cloid)
        return []


def _fill_rows(fills: list[dict], cloid: str, network: str, symbol: str,
               side: str) -> list[dict]:
    """Venue fills -> `apply_fill` kwargs. Idempotent on (network, venue_fill_id);
    the `<cloid>:<i>` fallback only stands in for a venue that sends no tid."""
    rows = []
    for i, f in enumerate(fills or ()):
        sz, px = _dec(f.get("sz") or f.get("size")), _dec(f.get("px") or f.get("price"))
        if sz is None or px is None or sz <= 0:
            continue
        rows.append({"network": network, "symbol": symbol, "side": side,
                     "price": px, "size": sz,
                     "fee_usd": _dec(f.get("fee")) or Decimal(0),
                     "venue_fill_id": str(f.get("tid") or f.get("hash") or f"{cloid}:{i}")})
    return rows


def _venue_target(vstatus: str | None, filled_total: Decimal, size: Decimal) -> str:
    """The local state the venue's own answer maps to. Fills win over the status."""
    if vstatus == "filled" or (size > 0 and filled_total >= size):
        return "filled"
    target = VENUE_STATUS.get(vstatus or "")
    if target in ("cancelled", "rejected"):
        return target
    if filled_total > 0:
        return "partially_filled"
    return "acknowledged"


def _path(cur: str, target: str, has_fills: bool) -> list[str]:
    """The legal hops from `cur` to `target`, or [] when nothing can be applied."""
    if cur == target or cur in om.TERMINAL:
        return []
    if target == "cancelled" and has_fills and cur in ("submitted", "acknowledged"):
        return ["partially_filled", "cancelled"]   # a partial fill before the cancel
    if target == "acknowledged" and cur not in ("submitted", "checked"):
        return []
    return [target]


async def _absorb(pool: asyncpg.Pool, order_id: UUID, *, venue: Venue, network: str,
                  run_id: UUID | None, actor: str, reason: str,
                  expire_when_absent: bool = False) -> ExecResult:
    """Read the venue's truth for ONE local order and move the local row to match.

    The venue is asked twice — `orderStatus` for the state/oid and the fills feed
    for what actually traded — because a status alone cannot tell a filled order
    from an unknown one, and "unknown" must never mean "expired" when fills exist.

    "Couldn't ask" is not "the venue has nothing": a timeout or 5xx leaves the row
    in its current non-terminal state with a `recover_deferred` record, because
    expiring it would free the cloid and the retry would send a SECOND order while
    the first may still be live on the venue. Only a successful, explicit unknown
    answer with no fills may expire.

    Fills land with their position movement in the transition transaction; when the
    venue reports its own fill ids they supersede the ack-derived aggregate for the
    same cloid, so the size is never counted twice. Nothing here ever resubmits.
    """
    row = await pool.fetchrow(
        """SELECT id, run_id, cloid, symbol, side, size, state, filled_size, stop_price,
                  reduce_only, order_role
             FROM orders WHERE id=$1""", order_id)
    if row is None:
        raise KeyError(f"no order {order_id}")
    run_id = run_id or row["run_id"]

    status, fills, errors = None, [], []
    try:
        status = await venue.order_status_by_cloid(row["cloid"])
    except Exception as e:  # noqa: BLE001 — recovery must never mask the outcome
        log.exception("cloid lookup failed for %s", row["cloid"])
        errors.append(f"order_status: {type(e).__name__}")
    try:
        fills = await venue.fills_by_cloid(row["cloid"]) or []
    except Exception as e:  # noqa: BLE001
        log.exception("fill lookup failed for %s", row["cloid"])
        errors.append(f"fills: {type(e).__name__}")

    vstatus, oid = _venue_truth(status)
    fill_rows = _fill_rows(fills, row["cloid"], network, row["symbol"], row["side"])
    venue_total = sum((f["size"] for f in fill_rows), Decimal(0))
    # The venue's own fill set is the record when it has one. `max()` let a locally
    # fabricated ack aggregate (a bigger number the venue never traded) mark an order
    # `filled` while the venue's fills were partial; the aggregate is a fallback for
    # a venue with no per-fill detail, never a floor under the venue's total.
    filled_total = venue_total if fill_rows else Decimal(row["filled_size"] or 0)

    if errors and not fill_rows:
        # Defer: leave the state alone, keep the cloid in play, surface the reason.
        async with pool.acquire() as conn:
            await conn.execute(
                """INSERT INTO order_events (order_id, from_state, to_state, reason,
                                             payload)
                   VALUES ($1,$2,$2,'recover_deferred',$3)""",
                order_id, row["state"],
                json.dumps({"errors": errors, "venue_status": vstatus}))
            await audit(conn, actor=actor, actor_type="system", action="recover_deferred",
                        network=network, run_id=run_id, order_id=order_id,
                        payload={"cloid": row["cloid"], "state": row["state"],
                                 "errors": errors})
        return ExecResult(status="deferred", order_id=order_id, state=row["state"],
                          reason=f"venue lookup failed ({', '.join(errors)}); row left "
                                 f"{row['state']}, cloid {row['cloid']} still reusable")

    if vstatus is None and not fill_rows:
        # Only a SUBMITTED row (never acknowledged, never filled) may be expired by
        # a lookup that provably saw nothing: expiring a `filled` row undoes a real
        # fill and frees its cloid, so the retry would send a SECOND entry. That edge
        # belongs to the operator (`reconcile.resolve_order`), never to recovery.
        if not expire_when_absent or row["state"] != "submitted":
            return ExecResult(status="noop", order_id=order_id, state=row["state"],
                              reason=f"venue reports nothing for this cloid; row is "
                                     f"{row['state']}, not expired by recovery")
        await om.transition(pool, order_id, "expired",
                            reason="submit_timeout_no_venue_order",
                            payload={"venue_status": status})
        return ExecResult(status="refused", order_id=order_id, state="expired")

    target = _venue_target(vstatus, filled_total, Decimal(row["size"]))
    steps = _path(row["state"], target, bool(fill_rows))
    if not steps:
        if not fill_rows:
            return ExecResult(status="noop", order_id=order_id, state=row["state"],
                              reason=f"already {row['state']} (venue reports {vstatus})")
        # Same state, more fills: the size still has to land (and the stop follow it).
        await om.apply_fills(pool, order_id, fills=fill_rows,
                             drop_fabricated_for=row["cloid"], reason=reason,
                             payload={"venue_status": vstatus})
    else:
        for i, step in enumerate(steps):
            await om.transition(
                pool, order_id, step, reason=reason,
                payload={"venue_status": vstatus, "fills": len(fill_rows)},
                sets={"venue_oid": oid} if oid and i == len(steps) - 1 else None,
                fills=fill_rows if i == 0 else None,
                drop_fabricated_for=row["cloid"] if fill_rows and i == 0 else None)

    final = await pool.fetchrow(
        "SELECT state, filled_size, avg_fill_price FROM orders WHERE id=$1", order_id)
    if (row["order_role"] == "entry" and not row["reduce_only"] and row["stop_price"]
            and Decimal(final["filled_size"]) > 0):
        await _sync_stop(pool, venue, order_id, network=network, run_id=run_id, actor=actor)
    return ExecResult(status="executed", order_id=order_id, state=final["state"],
                      filled_size=str(final["filled_size"]) or None,
                      avg_price=str(final["avg_fill_price"])
                      if final["avg_fill_price"] is not None else None)


async def _recover(pool: asyncpg.Pool, venue: Venue, order_id: UUID, cloid: str,
                   network: str, run_id: UUID, intent_id: UUID,
                   err: Exception, *, expire_when_absent: bool = True) -> ExecResult:
    """A submit failure is not a failure to retry: ask the venue about the cloid.

    The cloid's status AND its fills decide the outcome. Expiring is only allowed
    when the venue ANSWERS that no such order and no fills exist, because expiring a
    filled order would leave the gate reading flat while the venue holds a position.
    An unexpected exception (a bug in our own code, whose send state we cannot reason
    about) never expires: it defers.

    When the lookup itself fails, nothing is decided: the row keeps its non-terminal
    state (so its cloid is reused, never re-issued) and the caller gets `deferred`.
    """
    result = await _absorb(pool, order_id, venue=venue, network=network, run_id=run_id,
                           actor="executor", reason="recovered_by_cloid",
                           expire_when_absent=expire_when_absent)
    expired = result.state == "expired"
    # `noop` = the venue answered nothing and nothing may be decided locally.
    deferred = result.status in ("deferred", "noop")
    if result.status == "noop":
        # No state moved, so `_absorb` wrote no event: leave the trail anyway.
        async with pool.acquire() as conn:
            await conn.execute(
                """INSERT INTO order_events (order_id, from_state, to_state, reason,
                                             payload)
                   VALUES ($1,$2,$2,'recover_deferred',$3)""",
                order_id, result.state,
                json.dumps({"error": type(err).__name__, "venue_status": result.reason}))
    async with pool.acquire() as conn:
        await audit(conn, actor="executor", actor_type="system",
                    action=("exec_expired" if expired
                            else "exec_deferred" if deferred else "exec_recovered"),
                    network=network, run_id=run_id, order_id=order_id,
                    payload={"intent_id": str(intent_id), "cloid": cloid,
                             "state": result.state, "error": type(err).__name__,
                             "filled_size": result.filled_size})
    if expired:
        return ExecResult(status="refused", order_id=order_id, state="expired",
                          reason=f"submit_timeout: {type(err).__name__}; venue confirms no "
                                 f"order and no fills for cloid {cloid}")
    if deferred:
        return ExecResult(status="deferred", order_id=order_id, state=result.state,
                          reason=f"submit_failed: {type(err).__name__}; nothing decided "
                                 f"({result.reason}); row left {result.state} and cloid "
                                 f"{cloid} is reused, not re-issued")
    return ExecResult(status="executed", order_id=order_id, state=result.state,
                      reason="recovered from the venue's state + fills after a submit "
                             "failure (nothing was resubmitted)",
                      filled_size=result.filled_size, avg_price=result.avg_price)


async def ingest_order(pool: asyncpg.Pool, order_id: UUID, *, venue: Venue,
                       actor: str = "executor") -> ExecResult:
    """Pull the venue's fills for a resting/partial local order and apply them.

    The same ingest the timeout recovery uses: new fills are written with their
    position movement, the state follows the venue, and the stop is resized to the
    size that actually filled (a resting order with no stop gets one on first fill).
    """
    row = await pool.fetchrow("SELECT network, run_id FROM orders WHERE id=$1", order_id)
    if row is None:
        raise KeyError(f"no order {order_id}")
    logs.bind(network=row["network"], run_id=row["run_id"], order_id=order_id)
    result = await _absorb(pool, order_id, venue=venue, network=row["network"],
                           run_id=row["run_id"], actor=actor, reason="fill_ingested")
    async with pool.acquire() as conn:
        await audit(conn, actor=actor, actor_type="system",
                    action=("ingest_deferred" if result.status == "deferred"
                            else "fills_ingested"),
                    network=row["network"], run_id=row["run_id"], order_id=order_id,
                    payload={"state": result.state, "filled_size": result.filled_size,
                             "reason": result.reason})
    return result


# A fill ack is verified against `/info` before it is written. The venue's read
# models can trail the write path by a few hundred ms, so an immediate "unknown"
# gets a short bounded retry before the executor defers — no resubmit, ever.
ACK_VERIFY_RETRIES = 4
ACK_VERIFY_DELAY_S = 0.4


async def _ack_unverified(venue: Venue, cloid: str) -> dict | None:
    """The venue's answer when it does not know the order a fill ack claims.

    Only a venue with an independent ledger is asked (`verify_ack`): paper's ack IS
    the fill. `fills_by_cloid` has already answered "no fills for this cloid" before
    this runs, so an absent/unknown `orderStatus` is the contradiction — the venue
    has neither the order nor a fill for it, and the ack's size never existed.

    The read side can lag the write (live: an IOC `/info` lookup returned unknown
    immediately after the ack, then `filled` a moment later), so a bounded retry
    absorbs indexing lag. It never retries the SUBMIT — only the verification read.
    Returns None when the venue knows the order (the ack aggregate may then stand in
    as the record, as before), else a dict describing what the venue answered.
    """
    if not venue.verify_ack:
        return None
    answer: dict | None = None
    for attempt in range(ACK_VERIFY_RETRIES):
        try:
            status = await venue.order_status_by_cloid(cloid)
        except Exception as e:  # noqa: BLE001 — "couldn't ask" is not "it never filled"
            log.exception("ack verification failed for %s", cloid)
            answer = {"order_status_error": type(e).__name__}
        else:
            order = parse_order_status(status)
            if order is not None and order["oid"] is not None:
                return None       # the order exists: the ack aggregate stands in below
            answer = {"order_status": status}
        if attempt + 1 < ACK_VERIFY_RETRIES:
            await asyncio.sleep(ACK_VERIFY_DELAY_S)
    return answer


async def _settle(pool: asyncpg.Pool, venue: Venue, intent: OrderIntent, order_id: UUID,
                  cloid: str, ack: VenueAck, size: Decimal, tif: str, network: str,
                  run_id: UUID, intent_id: UUID, mark_ts, ref: Decimal,
                  px: Decimal, *, submit_ts: datetime, ack_ts: datetime) -> ExecResult:
    """Apply the ack: transition, fill+position (same tx), latency, audit.

    Two latency numbers leave here, both ending at the same local ack clock:
    `latency_ms` is the spec metric (gate market-data ts -> venue ack) and
    `venue_rtt_ms` is the pure venue round trip (submit start -> venue ack).
    """
    if not ack.accepted:
        await om.transition(pool, order_id, "rejected", reason="venue_reject",
                            payload={"reject_reason": ack.reject_reason},
                            sets={"reject_reason": ack.reject_reason})
        async with pool.acquire() as conn:
            await audit(conn, actor="executor", actor_type="system", action="order_rejected",
                        network=network, run_id=run_id, order_id=order_id,
                        payload={"intent_id": str(intent_id), "cloid": cloid,
                                 "reason": ack.reject_reason})
        return ExecResult(status="refused", order_id=order_id, state="rejected",
                          reason=ack.reject_reason)

    to_state, state_reason = om.next_state_for_ack(ack, tif=tif, size=size)
    # The venue's own per-fill ids are the record of what traded. Writing the ack's
    # aggregate ON TOP of them is what double-counts a partial fill, so the fills are
    # read first and the ack aggregate is recorded only when the venue reports no
    # fill detail for this cloid (paper, or a venue that has not indexed the order).
    fill_rows = _fill_rows(await _venue_fills(venue, cloid), cloid, network,
                           intent.symbol, intent.side.value)
    fill = None
    if fill_rows:
        venue_total = sum((f["size"] for f in fill_rows), Decimal(0))
        if size > 0 and venue_total >= size:
            to_state, state_reason = "filled", state_reason or "venue_fills_complete"
        else:
            to_state, state_reason = "partially_filled", state_reason
    elif ack.filled_size and ack.filled_size > 0:
        # A fill ack is a CLAIM. Verified against the venue before anything is
        # written: an order the venue does not know (and has no fills for) is not a
        # fill, and recording it leaves the gate sizing against a phantom position.
        answered = await _ack_unverified(venue, cloid)
        if answered is not None:
            cur_state = await pool.fetchval("SELECT state FROM orders WHERE id=$1", order_id)
            detail = {"cloid": cloid,
                      "ack": {"filled": str(ack.filled_size),
                              "avg_price": str(ack.avg_price) if ack.avg_price is not None
                              else None,
                              "venue_oid": ack.venue_oid, "fee_usd": str(ack.fee_usd),
                              "resting": ack.resting},
                      "venue": answered}
            async with pool.acquire() as conn:
                await conn.execute(
                    """INSERT INTO order_events (order_id, from_state, to_state, reason,
                                                 payload)
                       VALUES ($1,$2,$2,'ack_unverified',$3)""",
                    order_id, cur_state, json.dumps(detail, default=str))
                await audit(conn, actor="executor", actor_type="system",
                            action="exec_unverified", network=network, run_id=run_id,
                            order_id=order_id,
                            payload={"intent_id": str(intent_id), **detail})
            return ExecResult(status="deferred", order_id=order_id, state=cur_state,
                              reason=f"venue does not confirm the fill ack for cloid "
                                     f"{cloid} ({answered}); no fill written, no position "
                                     f"moved, row left {cur_state} for a retry/reconcile")
        # A venue that now confirms the order may also have its per-fill detail
        # available (the read side lagged). Use it when present — real fill ids and
        # fees — and fall back to the ack aggregate only when it still has none.
        late_rows = _fill_rows(await _venue_fills(venue, cloid), cloid, network,
                               intent.symbol, intent.side.value)
        if late_rows:
            fill_rows = late_rows
            venue_total = sum((f["size"] for f in fill_rows), Decimal(0))
            if size > 0 and venue_total >= size:
                to_state, state_reason = "filled", state_reason or "venue_fills_complete"
            else:
                to_state, state_reason = "partially_filled", state_reason
        else:
            # A filled ack with no avg_price still fills: price it off the ack, else the
            # price we sent. Dropping the fill would make the gate read flat exposure.
            fill_px = Decimal(ack.avg_price) if ack.avg_price is not None else px
            fill = {"network": network, "symbol": intent.symbol,
                    "side": intent.side.value, "price": fill_px,
                    "size": Decimal(ack.filled_size),
                    "fee_usd": Decimal(ack.fee_usd or 0),
                    "venue_fill_id": ack.venue_fill_id or f"{cloid}:0"}

    latency_ms = None
    venue_rtt_ms = max(0, int((ack_ts - submit_ts).total_seconds() * 1000))
    sets = {"venue_oid": ack.venue_oid}
    if mark_ts is not None:
        latency_ms = max(0, int((ack_ts - mark_ts).total_seconds() * 1000))
        sets["latency_ms"] = latency_ms
    row = await om.transition(
        pool, order_id, to_state, reason=state_reason or "venue_ack",
        payload={"venue_oid": ack.venue_oid, "filled": str(ack.filled_size),
                 "fills": len(fill_rows), "resting": ack.resting},
        sets=sets, fill=fill, fills=fill_rows,
        # The ack's audit entry commits WITH the state move: no window where the
        # order moved and the audit log never heard about it.
        audit_entry={"actor": "executor", "actor_type": "system", "action": "order_ack",
                     "network": network, "run_id": run_id, "order_id": order_id,
                     "payload": {"intent_id": str(intent_id), "cloid": cloid,
                                 "state": to_state, "latency_ms": latency_ms,
                                 "venue_rtt_ms": venue_rtt_ms,
                                 "filled": str(ack.filled_size), "mark": str(ref)}})

    log.info("order %s %s %s -> %s", order_id, intent.symbol, intent.side.value,
             row["to_state"])
    if fill is not None or fill_rows:
        await alerts.notify("fill", f"{intent.symbol} {intent.side.value}",
                            network=network, order=str(order_id),
                            state=row["to_state"],
                            filled=str(ack.filled_size or 0))
    if latency_ms is not None and mark_ts is not None:
        async with pool.acquire() as conn:
            await conn.execute(
                """INSERT INTO latency_samples (order_id, network, market_data_ts, ack_ts,
                                                latency_ms, submit_ts, venue_rtt_ms)
                   VALUES ($1,$2,$3,$4,$5,$6,$7)""",
                order_id, network, mark_ts, ack_ts, latency_ms, submit_ts, venue_rtt_ms)

    return ExecResult(status="executed", order_id=order_id, state=row["to_state"],
                      filled_size=str(ack.filled_size) if ack.filled_size else None,
                      avg_price=str(ack.avg_price) if ack.avg_price else None,
                      latency_ms=latency_ms)


@dataclass
class StopOutcome:
    """What `_sync_stop` did.

    `order_id is None` means nothing filled yet, so only a `stop_pending` event was
    written. `created` is True when this call inserted a new stop attempt row (a new
    cloid); False when an already-live stop was reused as-is. `ack` is the venue's
    reply for the submit this call made, and None when it made none.

    `reanchored` — the intent's stop sat on the wrong side of the actual fill (or
    outside the network's band) and was moved to the fill-side boundary before it
    could fire on placement. `flattened` — no reference price existed to re-anchor
    from, so the filled size was closed reduce-only instead of left naked.
    """

    order_id: UUID | None
    created: bool = False
    state: str | None = None
    size: Decimal | None = None
    trigger_price: Decimal | None = None
    ack: VenueAck | None = None
    flat: bool = False      # the position is already flat: no stop belongs here
    reanchored: bool = False
    flattened: bool = False
    reason: str | None = None


def reanchor_stop(*, side: str, intent_stop: Decimal, reference: Decimal | None,
                  fill: Decimal, sz_decimals: int,
                  band_pct: float) -> tuple[Decimal | None, str | None]:
    """(stop to place, why it moved) — the intent's stop, made safe for the FILL.

    A stop derived from a mark the target book never traded (mainnet 48155 -> 1%
    stop 47673 while testnet filled at 47400) is a sell stop ABOVE the fill: it fires
    the instant it rests and exits at a loss the thesis never chose. So the stop is
    re-anchored to the fill-side boundary using the intent's OWN relative stop
    distance (stop vs the price the trader grounded it on), at least one tick, and
    kept inside the network's band. `None` means no reference existed to measure the
    distance from — the caller must not leave the position naked.
    """
    tick = _vt(fill, sz_decimals)
    dist = abs(intent_stop - reference) if reference is not None else None
    if not stop_is_wrong_side(side, intent_stop, fill):
        dev = abs(intent_stop - fill) / fill * 100
        if dev <= Decimal(str(band_pct)):
            return intent_stop, None
        cap = fill * Decimal(str(band_pct)) / 100
        d = min(max(dist if dist is not None else abs(intent_stop - fill), tick), cap)
        new = fill - d if side == "buy" else fill + d
        return new, (f"stop {intent_stop} is {dev:.4f}% from the fill, outside the "
                     f"{band_pct}% band")
    if dist is None:
        return None, (f"stop {intent_stop} is on the wrong side of the fill {fill} "
                      f"and has no reference price to re-anchor from")
    d = max(dist, tick)
    return (fill - d if side == "buy" else fill + d), \
        f"stop {intent_stop} is on the wrong side of the fill {fill}"


async def _stop_reference(pool: asyncpg.Pool, parent) -> Decimal | None:
    """The price the intent's stop distance is measured from: the gate mark this
    entry was priced at (the data the trader actually saw), else its sent price."""
    if parent["gate_verdict_id"] is not None:
        mark = await pool.fetchval("SELECT mark_price FROM gate_verdicts WHERE id=$1",
                                   parent["gate_verdict_id"])
        if mark is not None:
            return Decimal(mark)
    if parent["price"] is not None:
        return Decimal(parent["price"])
    return None


async def _sync_stop(pool: asyncpg.Pool, venue: Venue, parent_id: UUID, *,
                     network: str, run_id: UUID | None,
                     actor: str = "executor") -> StopOutcome | None:
    """The protective stop, sized to what actually filled and resting on the venue.

    * nothing filled yet -> the stop is recorded as pending on the entry's event
      trail; the first fill ingestion places it (a full-size stop ahead of the
      position would be reduce-only but misleading, and a stop nobody resizes is
      the bug this replaces).
    * filled -> a reduce-only trigger order for exactly `filled_size`.
    * filled more -> the resting stop is cancelled and re-placed at the new size
      (the venue has no amend), which is why stops carry their own attempt.

    A stop that lives only in process memory does not count: every exit path here
    either rests a venue order or records why it could not.
    """
    parent = await pool.fetchrow(
        """SELECT id, run_id, intent_id, network, symbol, side, stop_price, reduce_only,
                  filled_size, price, avg_fill_price, gate_verdict_id
             FROM orders WHERE id=$1""", parent_id)
    if parent is None or parent["reduce_only"] or not parent["stop_price"]:
        return None
    run_id = run_id or parent["run_id"]
    filled = Decimal(parent["filled_size"] or 0)
    stop_px = Decimal(parent["stop_price"])

    if filled <= 0:
        await pool.execute(
            """INSERT INTO order_events (order_id, from_state, to_state, reason, payload)
               VALUES ($1,$2,$2,'stop_pending',$3)""",
            parent_id, await pool.fetchval("SELECT state FROM orders WHERE id=$1", parent_id),
            json.dumps({"stop_price": str(stop_px), "note": "placed on the first fill"}))
        return StopOutcome(order_id=None, size=filled, trigger_price=stop_px)

    # The stop MUST sit on the correct side of what actually filled, inside the
    # network's band. Re-checked on every sync (entry, ingest, ensure_stop): the
    # intent's stop came from a mark, and a mark the target book never traded puts a
    # sell stop above the fill, which fires on arrival. The intent's own relative
    # stop distance is re-applied from the fill; a naked position is never an outcome.
    stop_side = "sell" if parent["side"] == "buy" else "buy"
    sz_dec = await venue.sz_decimals(parent["symbol"])
    fill_px = Decimal(parent["avg_fill_price"] or parent["price"] or 0)
    reanchored, reanchor_reason = False, None
    if fill_px > 0:
        band = load_limits(network).price_band_pct
        effective, reanchor_reason = reanchor_stop(
            side=parent["side"], intent_stop=stop_px,
            reference=await _stop_reference(pool, parent), fill=fill_px,
            sz_decimals=sz_dec, band_pct=band)
        if effective is None:
            return await _flatten_unprotected(pool, venue, parent, filled, network,
                                              run_id, actor, reanchor_reason)
        reanchored = effective != stop_px
        stop_px = effective

    live = await pool.fetchrow(
        """SELECT id, cloid, size, price, state FROM orders
            WHERE parent_order_id=$1 AND order_role='stop'
              AND state <> ALL($2::text[]) ORDER BY created_at DESC LIMIT 1""",
        parent_id, sorted(om.TERMINAL))
    stop_px_rounded = _rps(stop_px, sz_dec, side=stop_side)
    if fill_px > 0 and stop_is_wrong_side(parent["side"], stop_px_rounded, fill_px):
        # Rounding must never carry a stop across the fill; one tick deeper if it did.
        bump = _vt(fill_px, sz_dec)
        stop_px_rounded = _rps(
            stop_px_rounded - bump if stop_side == "buy" else stop_px_rounded + bump,
            sz_dec, side=stop_side)

    # A stop protects a POSITION. A filled entry whose position is already flat — a
    # deferred fill ingested after the desk closed/flattened — must not rest a
    # reduce-only order with nothing to reduce. Record why, and take any live stop
    # down rather than leave an orphan on the venue.
    position = await pool.fetchval(
        "SELECT coalesce(size, 0) FROM positions WHERE network=$1 AND symbol=$2",
        parent["network"], parent["symbol"])
    if Decimal(position or 0) == 0:
        cancelled = False
        if live is not None:
            try:
                cancelled = await venue.cancel(live["cloid"], parent["symbol"])
            except (SubmitTimeout, TimeoutError, OSError, VenueError):
                log.exception("stop cancel failed for %s", live["cloid"])
            if cancelled:
                await om.transition(pool, live["id"], "cancelled", reason="position_flat",
                                    payload={"symbol": parent["symbol"],
                                             "stop_price": str(stop_px)})
        async with pool.acquire() as conn:
            await audit(conn, actor=actor, actor_type="system",
                        action="stop_skipped_flat", network=network, run_id=run_id,
                        order_id=live["id"] if live is not None else parent_id,
                        payload={"parent_order_id": str(parent_id),
                                 "symbol": parent["symbol"],
                                 "filled_size": str(filled),
                                 "live_stop_cancelled": cancelled,
                                 "reason": "local position is flat; a stop would protect "
                                           "nothing"})
        return StopOutcome(order_id=live["id"] if live is not None else None,
                           state="cancelled" if cancelled else
                           (live["state"] if live is not None else None),
                           size=Decimal(0), trigger_price=stop_px, flat=True)

    if (live is not None and Decimal(live["size"]) == filled
            and live["price"] is not None
            and Decimal(live["price"]) == stop_px_rounded):
        return StopOutcome(order_id=live["id"], state=live["state"],
                           size=Decimal(live["size"]),
                           trigger_price=Decimal(live["price"]))
    if live is not None:
        # The position grew, or the stop had to move: cancel the resting stop, then
        # terminal-ise its row. A `False` from the venue is a FAILED cancel, exactly
        # like an exception: the old stop is still live on the venue, so keeping the
        # row live is the only honest state. Terminalising it anyway would hide a
        # live order behind a `cancelled` row and place a SECOND stop next to it.
        cancel_error = None
        try:
            cancelled = await venue.cancel(live["cloid"], parent["symbol"])
            if not cancelled:
                cancel_error = "venue refused the stop cancel"
        except (SubmitTimeout, TimeoutError, OSError, VenueError):
            log.exception("stop cancel failed for %s", live["cloid"])
            cancel_error = "stop cancel raised"
        if cancel_error is not None:
            async with pool.acquire() as conn:
                await audit(conn, actor=actor, actor_type="system",
                            action="stop_cancel_failed", network=network, run_id=run_id,
                            order_id=live["id"],
                            payload={"cloid": live["cloid"], "reason": cancel_error,
                                     "new_size": str(filled)})
            # Keep the live row: never leave the position naked, never double-place.
            return StopOutcome(order_id=live["id"], state=live["state"],
                               size=Decimal(live["size"]),
                               trigger_price=Decimal(live["price"])
                               if live["price"] is not None else None)
        await om.transition(pool, live["id"], "cancelled",
                            reason="stop_reanchor" if reanchored else "stop_resize",
                            payload={"new_size": str(filled),
                                     "new_stop": str(stop_px_rounded)})

    attempt = await om.next_attempt(pool, parent["intent_id"], "stop", network)
    cloid = om.derive_cloid(parent["intent_id"], "stop", attempt)
    # The venue's price rules are applied ONCE, here: the rounded value is both the
    # row's price and the trigger handed to the adapter. Live: the raw stop went out
    # as `triggerPx` (47235.02, BTC allows one decimal) and the venue rejected the
    # stop, leaving the position unmanaged behind a `rejected` row. Side-aware: a
    # long's sell stop ceils, so the exit fires no later than the intent asked.
    async with pool.acquire() as conn:
        try:
            stop_id = await om.insert_order(
                conn, intent_id=parent["intent_id"], run_id=run_id, network=network,
                symbol=parent["symbol"], side=stop_side, order_type="market", tif="Gtc",
                size=filled, price=stop_px_rounded, leverage=None, stop_price=stop_px,
                take_profit=None, reduce_only=True, cloid=cloid, gate_verdict_id=None,
                mark_ts=None, order_role="stop", parent_order_id=parent_id, attempt=attempt)
        except om.DuplicateOrder:
            # A concurrent path (an ingest, the kill pass) already inserted this
            # stop attempt. Report the row that exists; when nothing live is left the
            # duplicate is recorded and this returns "no stop placed" — a kill cancel
            # pass once died here, aborting every cancel behind it.
            existing = await pool.fetchrow(
                """SELECT id, size, price, state FROM orders
                    WHERE parent_order_id=$1 AND order_role='stop'
                      AND state <> ALL($2::text[]) ORDER BY created_at DESC LIMIT 1""",
                parent_id, sorted(om.TERMINAL))
            if existing is not None:
                return StopOutcome(order_id=existing["id"], state=existing["state"],
                                   size=Decimal(existing["size"]),
                                   trigger_price=Decimal(existing["price"])
                                   if existing["price"] is not None else None)
            async with pool.acquire() as conn:
                await audit(conn, actor=actor, actor_type="system",
                            action="stop_place_failed", network=network, run_id=run_id,
                            order_id=parent_id,
                            payload={"parent_order_id": str(parent_id), "cloid": cloid,
                                     "reason": "duplicate stop cloid; another path won"})
            return StopOutcome(order_id=None, size=filled,
                               trigger_price=stop_px_rounded)
    if reanchored:
        parent_state = await pool.fetchval("SELECT state FROM orders WHERE id=$1",
                                           parent_id)
        detail = {"parent_order_id": str(parent_id),
                  "intent_stop": str(parent["stop_price"]), "fill": str(fill_px),
                  "placed_stop": str(stop_px_rounded), "reason": reanchor_reason,
                  "stop_order_id": str(stop_id)}
        await pool.execute(
            """INSERT INTO order_events (order_id, from_state, to_state, reason, payload)
               VALUES ($1,$2,$2,'stop_reanchored',$3)""",
            parent_id, parent_state, json.dumps(detail))
        async with pool.acquire() as conn:
            await audit(conn, actor=actor, actor_type="system", action="stop_reanchored",
                        network=network, run_id=run_id, order_id=stop_id, payload=detail)
    await om.transition(pool, stop_id, "checked", reason="stop_attach",
                        payload={"size": str(filled)})
    await om.transition(pool, stop_id, "submitted", reason="stop_submit")
    try:
        ack = await venue.submit(VenueOrder(
            network=network, symbol=parent["symbol"], side=stop_side, size=filled,
            price=stop_px_rounded, order_type="market", tif="Gtc",
            reduce_only=True, cloid=cloid, trigger_price=stop_px_rounded))
    except Exception as e:  # noqa: BLE001 — a failed stop submit must be recorded
        if isinstance(e, (TimeoutError, OSError, VenueError)):
            await om.transition(pool, stop_id, "expired", reason="stop_submit_timeout",
                                payload={"error": type(e).__name__})
        else:
            # Unexpected failure: the send state is unknown, so the row keeps its
            # cloid (looked up by the recovery scan) instead of being terminalised.
            await pool.execute(
                """INSERT INTO order_events (order_id, from_state, to_state, reason,
                                             payload)
                   VALUES ($1,'submitted','submitted','stop_submit_deferred',$2)""",
                stop_id, json.dumps({"error": type(e).__name__}))
        async with pool.acquire() as conn:
            await audit(conn, actor=actor, actor_type="system",
                        action="stop_place_failed", network=network, run_id=run_id,
                        order_id=stop_id, payload={"error": type(e).__name__})
        return StopOutcome(order_id=stop_id, created=True, state="submitted",
                           size=filled, trigger_price=stop_px_rounded)
    if not ack.accepted:
        await om.transition(
            pool, stop_id, "rejected", reason="stop_venue_reject",
            payload={"reject_reason": ack.reject_reason},
            sets={"reject_reason": ack.reject_reason},
            audit_entry={"actor": actor, "actor_type": "system",
                         "action": "stop_rejected", "network": network, "run_id": run_id,
                         "order_id": stop_id,
                         "payload": {"parent_order_id": str(parent_id),
                                     "trigger": str(stop_px_rounded),
                                     "reject_reason": ack.reject_reason}})
        return StopOutcome(order_id=stop_id, created=True, state="rejected",
                           size=filled, trigger_price=stop_px_rounded, ack=ack,
                           reanchored=reanchored)
    to_state, state_reason = om.next_state_for_ack(ack, tif="Gtc", size=filled)
    # A stop that FILLS on submission (a trigger the market had already crossed) is a
    # real reduce-only exit: the fill row and the position movement land in the same
    # transaction as the state, or the local position stays long behind a `filled`
    # stop and the venue holds nothing. `<cloid>:0` is the ack aggregate a later
    # venue fill set supersedes, exactly as on the entry path.
    stop_fill = None
    if ack.filled_size and Decimal(ack.filled_size) > 0:
        stop_fill = {"network": network, "symbol": parent["symbol"], "side": stop_side,
                     "price": Decimal(ack.avg_price) if ack.avg_price is not None
                     else stop_px_rounded,
                     "size": Decimal(ack.filled_size),
                     "fee_usd": Decimal(ack.fee_usd or 0),
                     "venue_fill_id": ack.venue_fill_id or f"{cloid}:0"}
    await om.transition(
        pool, stop_id, to_state, reason=state_reason or "stop_resting",
        payload={"venue_oid": ack.venue_oid, "stop": str(stop_px_rounded)},
        sets={"venue_oid": ack.venue_oid}, fill=stop_fill,
        audit_entry={"actor": actor, "actor_type": "system", "action": "stop_placed",
                     "network": network, "run_id": run_id, "order_id": stop_id,
                     "payload": {"parent_order_id": str(parent_id),
                                 "stop": str(stop_px_rounded), "cloid": cloid,
                                 "state": to_state, "size": str(filled)}})
    return StopOutcome(order_id=stop_id, created=True, state=to_state, size=filled,
                       trigger_price=stop_px_rounded, ack=ack, reanchored=reanchored,
                       reason=reanchor_reason)


async def _flatten_unprotected(pool: asyncpg.Pool, venue: Venue, parent, filled: Decimal,
                               network: str, run_id: UUID | None, actor: str,
                               reason: str | None) -> StopOutcome:
    """No reference price to re-anchor from: close the fill reduce-only instead.

    Leaving a position naked is not an acceptable outcome of a stop-safety check, so
    the filled slice (never more than the venue position) goes out as a reduce-only
    IOC at the venue's book. If even that cannot be sent, the refusal is audited
    loudly and `reconcile` keeps reporting the filled entry as `unprotected`.
    """
    pos = await pool.fetchval(
        "SELECT coalesce(size, 0) FROM positions WHERE network=$1 AND symbol=$2",
        network, parent["symbol"])
    size = min(filled, abs(Decimal(pos or 0)))
    side = "sell" if parent["side"] == "buy" else "buy"
    sz_dec = await venue.sz_decimals(parent["symbol"])
    size = _rs(size, sz_dec)
    best = None
    try:
        best = await venue.best_price(parent["symbol"], side)
    except Exception:  # noqa: BLE001 — the entry price is the fallback price
        log.exception("book lookup failed while flattening %s", parent["symbol"])
    px = _rps(Decimal(best), sz_dec, side=side) if best else (
        _rp(Decimal(parent["price"]), sz_dec) if parent["price"] is not None else None)
    detail = {"parent_order_id": str(parent["id"]), "symbol": parent["symbol"],
              "filled": str(filled), "flatten_size": str(size), "reason": reason}
    if size <= 0 or px is None or px <= 0:
        async with pool.acquire() as conn:
            await audit(conn, actor=actor, actor_type="system",
                        action="stop_reanchor_flatten_failed", network=network,
                        run_id=run_id, order_id=parent["id"],
                        payload={**detail, "why": "no size or no price to close at"})
        return StopOutcome(order_id=None, size=Decimal(0), flattened=True, reason=reason)

    attempt = await om.next_attempt(pool, parent["intent_id"], "close", network)
    cloid = om.derive_cloid(parent["intent_id"], "close", attempt)
    async with pool.acquire() as conn:
        order_id = await om.insert_order(
            conn, intent_id=parent["intent_id"], run_id=run_id, network=network,
            symbol=parent["symbol"], side=side, order_type="market", tif="Ioc",
            size=size, price=px, leverage=None, stop_price=None, take_profit=None,
            reduce_only=True, cloid=cloid, gate_verdict_id=None, mark_ts=None,
            order_role="close", parent_order_id=parent["id"], attempt=attempt)
    await om.transition(pool, order_id, "checked", reason="stop_flatten_unprotected",
                        payload={"size": str(size)})
    await om.transition(pool, order_id, "submitted", reason="stop_flatten_unprotected")
    try:
        ack = await venue.submit(VenueOrder(
            network=network, symbol=parent["symbol"], side=side, size=size, price=px,
            order_type="market", tif="Ioc", reduce_only=True, cloid=cloid))
    except Exception as e:  # noqa: BLE001 — a failed flatten must be recorded
        await om.transition(pool, order_id, "expired", reason="flatten_submit_timeout",
                            payload={"error": type(e).__name__})
        async with pool.acquire() as conn:
            await audit(conn, actor=actor, actor_type="system",
                        action="stop_reanchor_flatten_failed", network=network,
                        run_id=run_id, order_id=order_id,
                        payload={**detail, "error": type(e).__name__})
        return StopOutcome(order_id=order_id, state="expired", size=size,
                           flattened=True, reason=reason)
    if not ack.accepted:
        await om.transition(pool, order_id, "rejected", reason="flatten_venue_reject",
                            payload={"reject_reason": ack.reject_reason},
                            sets={"reject_reason": ack.reject_reason})
        async with pool.acquire() as conn:
            await audit(conn, actor=actor, actor_type="system",
                        action="stop_reanchor_flatten_failed", network=network,
                        run_id=run_id, order_id=order_id,
                        payload={**detail, "reject_reason": ack.reject_reason})
        return StopOutcome(order_id=order_id, state="rejected", size=size,
                           flattened=True, reason=reason)
    to_state, state_reason = om.next_state_for_ack(ack, tif="Ioc", size=size)
    fill = None
    if ack.filled_size and Decimal(ack.filled_size) > 0:
        fill = {"network": network, "symbol": parent["symbol"], "side": side,
                "price": Decimal(ack.avg_price) if ack.avg_price is not None else px,
                "size": Decimal(ack.filled_size), "fee_usd": Decimal(ack.fee_usd or 0),
                "venue_fill_id": ack.venue_fill_id or f"{cloid}:0"}
    await om.transition(
        pool, order_id, to_state, reason=state_reason or "stop_flatten_unprotected",
        payload={"venue_oid": ack.venue_oid}, sets={"venue_oid": ack.venue_oid},
        fill=fill,
        audit_entry={"actor": actor, "actor_type": "system",
                     "action": "stop_reanchor_flatten", "network": network,
                     "run_id": run_id, "order_id": order_id,
                     "payload": {**detail, "state": to_state, "cloid": cloid}})
    return StopOutcome(order_id=order_id, created=True, state=to_state, size=size,
                       flattened=True, reason=reason)


async def ensure_stop(pool: asyncpg.Pool, order_id: UUID, *, venue: Venue,
                      actor: str = "operator") -> dict:
    """Recover a FILLED entry whose protective stop never rested on the venue.

    The live case: the stop was rejected for an unrounded trigger price, so the
    position stands with no venue-side protection. This re-runs the SAME placement
    path the executor uses (`_sync_stop`) for the entry's own `filled_size`, so a
    rejected stop gets a new attempt/cloid and a live one is reported, not duplicated.

    It never opens a position and never resubmits an entry: a non-`filled` entry is
    refused. Mainnet still needs the operator's unlock window and the kill switch
    still blocks new orders — this is a new venue order, and neither lock is skipped
    just because the order happens to be protective.
    """
    row = await pool.fetchrow(
        """SELECT id, run_id, network, symbol, state, order_role, reduce_only,
                  stop_price, filled_size
             FROM orders WHERE id=$1""", order_id)
    if row is None:
        raise KeyError(f"no order {order_id}")
    if row["order_role"] != "entry" or row["reduce_only"]:
        raise ExecRefused(f"ensure_stop needs an opening entry, {order_id} is "
                          f"{row['order_role']}{' (reduce-only)' if row['reduce_only'] else ''}")
    if row["state"] != "filled":
        raise ExecRefused(f"ensure_stop needs a filled entry: order {order_id} is "
                          f"{row['state']}")
    if not row["stop_price"]:
        raise ExecRefused(f"order {order_id} carries no stop_price to place")
    network = row["network"]
    if venue.network != network:
        raise ExecRefused(f"venue is {venue.network}, order {order_id} is {network}")
    if network == "mainnet" and not await is_unlocked(pool, network):
        raise ExecRefused("mainnet is locked: operator unlock required")
    if await is_engaged(pool, network):
        raise ExecRefused("kill_switch engaged: re-arm before placing a protective stop")

    stop = await _sync_stop(pool, venue, order_id, network=network,
                            run_id=row["run_id"], actor=actor)
    if stop is not None and stop.flat:
        raise ExecRefused(f"the {row['symbol']} position is flat: no stop belongs here "
                          f"(any live stop was cancelled)")
    if stop is not None and stop.flattened:
        raise ExecRefused(f"no reference price to re-anchor the stop from; the "
                          f"{row['symbol']} position was closed reduce-only instead "
                          f"({stop.reason})")
    if stop is None or stop.order_id is None:
        raise ExecRefused(f"no stop was placed for {order_id} "
                          f"({stop.reason if stop is not None and stop.reason
                             else 'nothing filled'})")

    # A non-terminal local stop row is only a CLAIM about the venue. A stop the
    # venue no longer holds protects nothing, so it is cancelled locally and a real
    # one is placed — exactly the class of lie `--ensure-stop` exists to repair.
    if not stop.created and venue.verify_ack:
        stop_row = await pool.fetchrow(
            "SELECT cloid, venue_oid FROM orders WHERE id=$1", stop.order_id)
        held = await venue_open_keys(venue)
        if (stop_row["cloid"] not in held
                and str(stop_row["venue_oid"]) not in held):
            await om.transition(
                pool, stop.order_id, "cancelled", reason="stop_missing_on_venue",
                payload={"cloid": stop_row["cloid"], "venue_oid": stop_row["venue_oid"]},
                audit_entry={"actor": actor, "actor_type": "operator",
                             "action": "stop_missing_on_venue", "network": network,
                             "run_id": row["run_id"], "order_id": stop.order_id,
                             "payload": {"parent_order_id": str(order_id),
                                         "cloid": stop_row["cloid"],
                                         "venue_oid": stop_row["venue_oid"],
                                         "note": "local row claimed a stop the venue does "
                                                 "not hold; re-placing"}})
            stop = await _sync_stop(pool, venue, order_id, network=network,
                                    run_id=row["run_id"], actor=actor)
            if stop is None or stop.order_id is None or stop.flat:
                raise ExecRefused(f"no stop could be placed for {order_id} after the "
                                  f"venue showed none")

    stop_row = await pool.fetchrow(
        """SELECT id, cloid, state, size, price, venue_oid, reject_reason, attempt
             FROM orders WHERE id=$1""", stop.order_id)
    out = {
        "parent_order_id": str(order_id),
        "stop_order_id": str(stop.order_id),
        "created": stop.created,
        "state": stop_row["state"],
        "size": str(stop_row["size"]),
        "trigger_price": str(stop_row["price"]) if stop_row["price"] is not None else None,
        "cloid": stop_row["cloid"],
        "venue_oid": stop_row["venue_oid"],
        "reject_reason": stop_row["reject_reason"],
        "attempt": stop_row["attempt"],
        "reanchored": stop.reanchored,
        "ack": ({"accepted": stop.ack.accepted, "resting": stop.ack.resting,
                 "filled": str(stop.ack.filled_size),
                 "avg_price": str(stop.ack.avg_price) if stop.ack.avg_price is not None
                 else None,
                 "reject_reason": stop.ack.reject_reason,
                 "ack_ts": stop.ack.ack_ts.isoformat()}
                if stop.ack is not None else None),
    }
    async with pool.acquire() as conn:
        await audit(conn, actor=actor, actor_type="operator", action="stop_ensured",
                    network=network, run_id=row["run_id"], order_id=stop.order_id,
                    payload={"parent_order_id": str(order_id), "created": stop.created,
                             "state": out["state"], "trigger": out["trigger_price"],
                             "size": out["size"], "cloid": out["cloid"]})
    return out


async def execute_after_pass(pool: asyncpg.Pool, intent: OrderIntent) -> ExecResult:
    """Auto-mode hook called by the pipeline right after a pass verdict.

    Re-checks the PM decision here too: auto mode still never trades a rejection.
    """
    pm = await _pm_action(pool, intent.run_id)
    if pm == "reject":
        return ExecResult(status="refused", reason="pm_reject: the PM rejected this intent")
    return await execute_approved(pool, intent.intent_id, actor="auto_executor")


async def _main_async() -> None:
    import argparse
    import json

    from app.db import init_db

    ap = argparse.ArgumentParser(
        description="Execute one approved intent, or restore a filled entry's stop")
    target = ap.add_mutually_exclusive_group(required=True)
    target.add_argument("--intent-id")
    target.add_argument("--ensure-stop", metavar="ORDER_ID",
                        help="verify/create the reduce-only stop for a FILLED entry")
    ap.add_argument("--actor", default="operator")
    args = ap.parse_args()
    logs.setup()
    pools = await init_db()
    try:
        if args.ensure_stop:
            order_id = UUID(args.ensure_stop)
            network = await pools.fetchval("SELECT network FROM orders WHERE id=$1", order_id)
            if network is None:
                raise SystemExit(f"no order {order_id}")
            if network != settings.network:
                raise SystemExit(f"order is {network}, executor is {settings.network}; "
                                 "switch network first")
            venue = build_venue(network, read_only=False)
            try:
                out = await ensure_stop(pools, order_id, venue=venue, actor=args.actor)
            finally:
                await venue.aclose()
            print(json.dumps(out, indent=2))
            return
        result = await execute_approved(pools, UUID(args.intent_id))
        print(json.dumps(
            {"status": result.status, "order_id": str(result.order_id) if result.order_id
             else None, "state": result.state, "reason": result.reason,
             "filled_size": result.filled_size, "avg_price": result.avg_price,
             "latency_ms": result.latency_ms,
             "stop_order_id": str(result.stop_order_id) if result.stop_order_id else None},
            indent=2))
    finally:
        await pools.close()


def main() -> None:
    import asyncio

    asyncio.run(_main_async())


if __name__ == "__main__":
    main()


__all__ = ["ExecRefused", "ExecResult", "StopOutcome", "ensure_stop", "execute_approved",
           "execute_after_pass", "find_run_for_intent", "ingest_order"]
