"""`execute_approved(pool, intent_id)` — the only path from an approved intent to a
venue order.

Order of operations (each one refuses rather than guesses):

1. atomically claim the intent's single execution slot (`approvals.claim`);
2. load the authoritative intent (operator edits win over PM resizes);
3. **re-gate now** — a ticket approved minutes ago is not a licence to trade on
   stale data, a raised kill switch, or a locked network (B3);
4. refuse a PM-rejected decision (B6) and any run/verdict network mismatch (B2);
5. build a venue for the ACTIVE network only (mainnet with no key never builds);
6. round to venue rules and re-check min notional AFTER the floor (B13);
7. run the state machine: intent -> checked -> submitted -> ack; one conditional
   UPDATE + event per move; the fill and the position land in the same tx (B8);
8. place the protective stop as a venue-resident reduce-only trigger order;
9. record latency from the gate's market-data timestamp to the ack.

A timeout is never a resubmit: the order is looked up by cloid first (B5).
"""
import logging
from dataclasses import dataclass, field
from decimal import Decimal
from uuid import UUID

import asyncpg

from app.config import settings
from app.contracts import GateMode, OrderIntent
from app.exec import orders as om
from app.exec.hyperliquid import RoundError, check_min_notional
from app.exec.hyperliquid import round_price as _rp
from app.exec.hyperliquid import round_size as _rs
from app.exec.venue import Venue, VenueAck, VenueError, VenueOrder, build_venue
from app.risk import approvals
from app.risk.audit import audit
from app.risk.gate import gate
from app.risk.kill import is_engaged
from app.risk.limits import load_limits
from app.risk.unlock import is_unlocked

log = logging.getLogger("exec")

MARKET_SLIPPAGE = Decimal("0.05")  # aggressive-limit wrapper for a "market" order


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


def _venue_order(intent: OrderIntent, sz: Decimal, cloid: str, price: Decimal, *,
                 reduce_only: bool = False, trigger: Decimal | None = None,
                 tif: str | None = None) -> VenueOrder:
    return VenueOrder(
        network=settings.network, symbol=intent.symbol, side=intent.side.value,
        size=sz, price=price, order_type=intent.order_type.value,
        tif=tif or intent.time_in_force.value, reduce_only=reduce_only, cloid=cloid,
        trigger_price=trigger)


async def execute_approved(pool: asyncpg.Pool, intent_id: UUID, *,
                           venue: Venue | None = None, marks: dict | None = None,
                           actor: str = "executor") -> ExecResult:
    network = settings.network
    run_id = await find_run_for_intent(pool, intent_id)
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

    intent = await approvals.load_intent(pool, run_id)
    if intent.intent_id != intent_id:
        return await _refuse(pool, intent_id, run_id, network=network,
                             reason=f"intent {intent_id} is not the authoritative intent "
                                    f"for run {run_id} (latest is {intent.intent_id})")

    # B2: the run that produced the intent must belong to the active network.
    run_network = await pool.fetchval("SELECT network FROM runs WHERE id=$1", run_id)
    if run_network != network:
        return await _refuse(pool, intent_id, run_id, network=network,
                             reason=f"network mismatch: run is {run_network}, "
                                    f"executor is {network}")

    # B6: the PM rejected this size — never execute it, even in auto mode.
    pm = await _pm_action(pool, run_id)
    if pm is None:
        return await _refuse(pool, intent_id, run_id, network=network,
                             reason="no PM decision for this run")
    if pm == "reject":
        return await _refuse(pool, intent_id, run_id, network=network,
                             reason="pm_reject: the PM rejected this intent")

    # B3: re-gate immediately before submit. Kill switch and lock are re-read here.
    verdict = await gate(pool, intent, actor=actor, actor_type="system")
    if verdict.verdict != "pass":
        return await _refuse(pool, intent_id, run_id, network=network,
                             reason="regate_reject: " + "; ".join(verdict.reasons))
    if verdict.network.value != network:
        return await _refuse(pool, intent_id, run_id, network=network,
                             reason=f"verdict network {verdict.network} != active {network}")
    if await is_engaged(pool, network):
        return await _refuse(pool, intent_id, run_id, network=network,
                             reason="kill_switch engaged between claim and submit")
    if verdict.mark_price is None:
        return await _refuse(pool, intent_id, run_id, network=network,
                             reason="no mark price to size the order against")

    ref = Decimal(verdict.mark_price)
    mark_ts = verdict.data_ts

    # B11/B2: a venue is built for the ACTIVE network only; mainnet needs a live
    # operator unlock AND a configured key, otherwise building raises.
    if venue is None:
        read_only = network == "mainnet" and not await is_unlocked(pool, network)
        if read_only:
            return await _refuse(pool, intent_id, run_id, network=network,
                                 reason="mainnet is locked: operator unlock required")
        marks = marks or {intent.symbol: (ref, mark_ts)}
        try:
            venue = build_venue(network, marks=marks, read_only=read_only)
        except VenueError as e:
            return await _refuse(pool, intent_id, run_id, network=network,
                                 reason=f"venue_unavailable: {e}")

    sz_dec = await venue.sz_decimals(intent.symbol)
    size = _rs(intent.notional_usd / ref, sz_dec)
    if size <= 0:
        return await _refuse(pool, intent_id, run_id, network=network,
                             reason=f"size rounds to zero at {sz_dec} decimals")
    if intent.order_type.value == "market":
        px = _rp(ref * (1 + MARKET_SLIPPAGE) if intent.side == "buy"
                 else ref * (1 - MARKET_SLIPPAGE), sz_dec)
        tif = "Ioc"
    else:
        px = _rp(Decimal(intent.limit_price or ref), sz_dec)
        tif = intent.time_in_force.value
    try:
        # B13: the floor happens first, then the venue minimum is re-checked.
        check_min_notional(size, ref)
    except RoundError as e:
        return await _refuse(pool, intent_id, run_id, network=network, reason=str(e))

    cloid = om.derive_cloid(intent_id, "entry", 0)
    vorder = _venue_order(intent, size, cloid, px, tif=tif)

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
                order_role="entry")
        except om.DuplicateOrder as e:
            return ExecResult(status="noop", reason=str(e))
    await om.transition(pool, order_id, "checked", reason="regate_pass",
                        payload={"verdict_id": str(verdict.verdict_id),
                                 "checks": len(verdict.checks)})
    await om.transition(pool, order_id, "submitted", reason="submit",
                        payload={"cloid": cloid, "size": str(size), "price": str(px)})

    try:
        ack = await venue.submit(vorder)
    except (TimeoutError, OSError, VenueError) as e:
        return await _recover(pool, venue, order_id, cloid, network, run_id, intent_id, e)

    result = await _settle(pool, venue, intent, order_id, cloid, ack, size, tif,
                           network, run_id, intent_id, mark_ts, ref)

    # Protective stop: rests on the venue as a reduce-only trigger order.
    if (not intent.reduce_only and intent.stop_loss
            and result.state in ("acknowledged", "partially_filled", "filled")):
        result.stop_order_id = await _place_stop(pool, venue, intent, order_id,
                                                 sz_dec, result, network, run_id)
    return result


async def _recover(pool: asyncpg.Pool, venue: Venue, order_id: UUID, cloid: str,
                   network: str, run_id: UUID, intent_id: UUID,
                   err: Exception) -> ExecResult:
    """A submit timeout is not a failure to retry: ask the venue about the cloid."""
    status = None
    try:
        status = await venue.order_status_by_cloid(cloid)
    except Exception:  # noqa: BLE001 — recovery lookup must never mask the outcome
        log.exception("cloid lookup failed for %s", cloid)
    if status is None:
        await om.transition(pool, order_id, "expired", reason="submit_timeout_no_venue_order",
                            payload={"error": type(err).__name__})
        async with pool.acquire() as conn:
            await audit(conn, actor="executor", actor_type="system", action="exec_expired",
                        network=network, run_id=run_id, order_id=order_id,
                        payload={"intent_id": str(intent_id), "cloid": cloid,
                                 "error": type(err).__name__})
        return ExecResult(status="refused", order_id=order_id, state="expired",
                          reason=f"submit_timeout: {type(err).__name__}; no venue order "
                                 f"for cloid {cloid}")
    async with pool.acquire() as conn:
        await audit(conn, actor="executor", actor_type="system", action="exec_recovered",
                    network=network, run_id=run_id, order_id=order_id,
                    payload={"intent_id": str(intent_id), "cloid": cloid,
                             "status": status})
    await om.transition(pool, order_id, "acknowledged", reason="recovered_by_cloid",
                        payload={"status": status})
    return ExecResult(status="executed", order_id=order_id, state="acknowledged",
                      reason="recovered by cloid lookup after a submit timeout")


async def _settle(pool: asyncpg.Pool, venue: Venue, intent: OrderIntent, order_id: UUID,
                  cloid: str, ack: VenueAck, size: Decimal, tif: str, network: str,
                  run_id: UUID, intent_id: UUID, mark_ts, ref: Decimal) -> ExecResult:
    """Apply the ack: transition, fill+position (same tx), latency, audit."""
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
    fill = None
    if ack.filled_size and ack.filled_size > 0 and ack.avg_price is not None:
        fill = {"network": network, "symbol": intent.symbol, "side": intent.side.value,
                "price": Decimal(ack.avg_price), "size": Decimal(ack.filled_size),
                "fee_usd": Decimal(ack.fee_usd or 0),
                "venue_fill_id": ack.venue_fill_id or f"{cloid}:0"}

    latency_ms = None
    sets = {"venue_oid": ack.venue_oid}
    if mark_ts is not None:
        latency_ms = max(0, int((ack.ack_ts - mark_ts).total_seconds() * 1000))
        sets["latency_ms"] = latency_ms
    row = await om.transition(pool, order_id, to_state, reason=state_reason or "venue_ack",
                              payload={"venue_oid": ack.venue_oid,
                                       "filled": str(ack.filled_size),
                                       "resting": ack.resting},
                              sets=sets, fill=fill)

    if latency_ms is not None and mark_ts is not None:
        async with pool.acquire() as conn:
            await conn.execute(
                """INSERT INTO latency_samples (order_id, network, market_data_ts, ack_ts,
                                                latency_ms)
                   VALUES ($1,$2,$3,$4,$5)""",
                order_id, network, mark_ts, ack.ack_ts, latency_ms)

    async with pool.acquire() as conn:
        await audit(conn, actor="executor", actor_type="system", action="order_ack",
                    network=network, run_id=run_id, order_id=order_id,
                    payload={"intent_id": str(intent_id), "cloid": cloid,
                             "state": row["to_state"], "latency_ms": latency_ms,
                             "filled": str(ack.filled_size), "mark": str(ref)})
    return ExecResult(status="executed", order_id=order_id, state=row["to_state"],
                      filled_size=str(ack.filled_size) if ack.filled_size else None,
                      avg_price=str(ack.avg_price) if ack.avg_price else None,
                      latency_ms=latency_ms)


async def _place_stop(pool: asyncpg.Pool, venue: Venue, intent: OrderIntent,
                      parent_id: UUID, sz_dec: int, result: ExecResult,
                      network: str, run_id: UUID) -> UUID | None:
    """Reduce-only trigger stop resting on the venue, linked to its parent order."""
    stop_side = "sell" if intent.side == "buy" else "buy"
    stop_size = Decimal(result.filled_size) if result.filled_size else None
    if stop_size is None:
        size_val = await pool.fetchval("SELECT size FROM orders WHERE id=$1", parent_id)
        stop_size = Decimal(size_val)
    stop_px = Decimal(intent.stop_loss)
    cloid = om.derive_cloid(intent.intent_id, "stop", 0)
    async with pool.acquire() as conn:
        try:
            stop_id = await om.insert_order(
                conn, intent_id=intent.intent_id, run_id=run_id, network=network,
                symbol=intent.symbol, side=stop_side, order_type="market",
                tif="Gtc", size=stop_size, price=_rp(stop_px, sz_dec),
                leverage=None, stop_price=stop_px, take_profit=None, reduce_only=True,
                cloid=cloid, gate_verdict_id=None, mark_ts=None, order_role="stop",
                parent_order_id=parent_id)
        except om.DuplicateOrder:
            return None
    await om.transition(pool, stop_id, "checked", reason="stop_attach")
    await om.transition(pool, stop_id, "submitted", reason="stop_submit")
    try:
        ack = await venue.submit(VenueOrder(
            network=network, symbol=intent.symbol, side=stop_side, size=stop_size,
            price=_rp(stop_px, sz_dec), order_type="market", tif="Gtc",
            reduce_only=True, cloid=cloid, trigger_price=stop_px))
    except (TimeoutError, OSError, VenueError) as e:
        await om.transition(pool, stop_id, "expired", reason="stop_submit_timeout",
                            payload={"error": type(e).__name__})
        async with pool.acquire() as conn:
            await audit(conn, actor="executor", actor_type="system",
                        action="stop_place_failed", network=network, run_id=run_id,
                        order_id=stop_id, payload={"error": type(e).__name__})
        return stop_id
    if not ack.accepted:
        await om.transition(pool, stop_id, "rejected", reason="stop_venue_reject",
                            payload={"reject_reason": ack.reject_reason},
                            sets={"reject_reason": ack.reject_reason})
        return stop_id
    to_state, state_reason = om.next_state_for_ack(ack, tif="Gtc", size=stop_size)
    await om.transition(pool, stop_id, to_state, reason=state_reason or "stop_resting",
                        payload={"venue_oid": ack.venue_oid, "stop": str(stop_px)},
                        sets={"venue_oid": ack.venue_oid})
    async with pool.acquire() as conn:
        await audit(conn, actor="executor", actor_type="system", action="stop_placed",
                    network=network, run_id=run_id, order_id=stop_id,
                    payload={"parent_order_id": str(parent_id), "stop": str(stop_px),
                             "cloid": cloid, "state": to_state})
    return stop_id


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

    ap = argparse.ArgumentParser(description="Execute one approved intent")
    ap.add_argument("--intent-id", required=True)
    args = ap.parse_args()
    pools = await init_db()
    try:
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


__all__ = ["ExecRefused", "ExecResult", "execute_approved", "execute_after_pass",
           "find_run_for_intent"]
