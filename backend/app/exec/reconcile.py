"""Restart reconciliation: diffs local orders against the venue, never overwrites.

Every run writes one `reconciliations` row with what it saw:
`local_only`, `venue_only`, `state_mismatch`, `size_mismatch`. An operator
resolves; the executor never "fixes" a local record silently.

Also the cloid recovery scan: a local order that never reached a terminal state
is looked up on the venue BY CLOID before the executor would consider a new
attempt (B5), and `cancel_open_orders` gives the kill switch a venue handle (B12).

CLI: python -m app.exec.reconcile --network testnet [--cancel-dry-run]
     python -m app.exec.reconcile --resolve-order <order_id> --state expired \
            --reason venue_unknown_after_ack
"""
import argparse
import asyncio
import json
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

import asyncpg

from app.config import settings
from app.exec import orders as om
from app.exec.hyperliquid import parse_order_status
from app.exec.venue import Venue, VenueError, build_venue
from app.risk.audit import audit

READ_ONLY = True  # reconcile never writes venue state; --cancel-dry-run only reads


def _dec(v) -> Decimal | None:
    try:
        return Decimal(str(v))
    except (TypeError, ValueError):
        return None


async def _venue_open(venue: Venue) -> dict[str, dict]:
    """Open venue orders keyed by cloid, falling back to oid."""
    out: dict[str, dict] = {}
    for o in await venue.open_orders():
        key = o.get("cloid") or str(o.get("oid"))
        out[key] = o
    return out


async def reconcile(pool: asyncpg.Pool, network: str,
                    venue: Venue | None = None) -> dict:
    """Diff local vs venue for `network`, persist the report, return it."""
    started = datetime.now(tz=UTC)
    diffs: dict = {"local_only": [], "venue_only": [], "state_mismatch": [],
                   "size_mismatch": []}
    if network == "paper":
        # Paper state IS local state; there is no external ledger to diff against.
        diffs["note"] = "paper venue has no external state; nothing to reconcile"
    else:
        if venue is None:
            venue = build_venue(network, read_only=READ_ONLY)
        local = {r["cloid"]: r for r in await om.open_local_orders(pool, network)}
        venue_open = await _venue_open(venue)

        for cloid, row in local.items():
            v = venue_open.get(cloid) or venue_open.get(str(row["venue_oid"]))
            if v is None:
                parsed = parse_order_status(await venue.order_status_by_cloid(cloid))
                status = parsed["status"] if parsed else None
                if status in ("filled", "canceled", "cancelled", "rejected"):
                    diffs["state_mismatch"].append(
                        {"cloid": cloid, "local_state": row["state"],
                         "venue_status": status})
                else:
                    diffs["local_only"].append(
                        {"cloid": cloid, "state": row["state"], "oid": row["venue_oid"]})
                continue
            sz_local = _dec(row["size"])
            sz_venue = _dec(v.get("sz") or v.get("origSz"))
            if sz_local is not None and sz_venue is not None and sz_local != sz_venue:
                diffs["size_mismatch"].append(
                    {"cloid": cloid, "local_size": str(sz_local), "venue_size": str(sz_venue)})
        for key, v in venue_open.items():
            if key not in local and not any(
                    str(r["venue_oid"]) == key for r in local.values()):
                diffs["venue_only"].append(
                    {"cloid": v.get("cloid"), "oid": v.get("oid"), "coin": v.get("coin"),
                     "sz": v.get("sz")})
        await venue.aclose()

    finished = datetime.now(tz=UTC)
    async with pool.acquire() as conn:
        async with conn.transaction():
            rec_id = await conn.fetchval(
                """INSERT INTO reconciliations (network, started_at, finished_at, diffs)
                   VALUES ($1,$2,$3,$4::jsonb) RETURNING id""",
                network, started, finished, json.dumps(diffs, default=str))
            await audit(conn, actor="reconcile", actor_type="system",
                        action="reconcile", network=network,
                        payload={"reconciliation_id": rec_id,
                                 "counts": {k: len(v) for k, v in diffs.items()
                                            if isinstance(v, list)}})
    return {"reconciliation_id": rec_id, "network": network, "diffs": diffs}


async def cancel_open_orders(pool: asyncpg.Pool, network: str, *,
                             venue: Venue | None = None, apply: bool = False,
                             actor: str = "operator", reason: str = "kill_switch") -> dict:
    """Cancel every non-terminal order for `network`.

    Paper has no venue, so `apply` transitions local rows (that IS the paper venue).
    Testnet/mainnet cancels on the venue only when an operator explicitly asks
    (`--apply`); without it this is a dry-run report. Positions are never
    flattened here — that stays an explicit operator action on the venue.

    Fills come FIRST: a partial fill the venue has already executed is ingested
    before the row goes terminal, otherwise the cancel orphans it and the local
    position understates the venue until a later reconcile. Only then is the order
    cancelled, and the surviving position keeps a stop sized to what actually filled.
    """
    # Lazy import: runner imports the risk package, so the dependency stays one-way.
    from app.exec.runner import _sync_stop, ingest_order

    local = await om.open_local_orders(pool, network)
    report = {"network": network, "apply": apply, "orders": [r["cloid"] for r in local],
              "cancelled": [], "failed": [], "skipped": []}
    if not apply:
        return report
    if venue is None:
        # Paper builds a PaperVenue too: cancelling by cloid is the same call on
        # every target, and paper's own cancel is what the in-process mirror is.
        venue = build_venue(network, read_only=False)
    holding: list[UUID] = []
    for snap in local:
        try:
            # Re-read: an earlier row in this pass may have moved it (a stop resize
            # cancels the old stop), and a stale snapshot must not be double-handled.
            row = await pool.fetchrow(
                """SELECT id, cloid, symbol, state, order_role, reduce_only, stop_price,
                          filled_size
                     FROM orders WHERE id=$1""", snap["id"])
            if row is None or row["state"] in om.TERMINAL:
                report["skipped"].append({"cloid": snap["cloid"],
                                          "reason": f"already {row['state'] if row else 'gone'}"})
                continue
            # The venue only knows this cloid once it was submitted.
            if row["state"] in ("submitted", "acknowledged", "partially_filled"):
                await ingest_order(pool, row["id"], venue=venue, actor=actor)
                row = await pool.fetchrow(
                    """SELECT id, cloid, symbol, state, order_role, reduce_only,
                              stop_price, filled_size FROM orders WHERE id=$1""",
                    row["id"])
                if row["state"] in om.TERMINAL:
                    report["skipped"].append(
                        {"cloid": row["cloid"],
                         "reason": f"{row['state']} after fill ingest; nothing to cancel"})
            if row["state"] not in om.TERMINAL:
                if not await venue.cancel(row["cloid"], row["symbol"]):
                    report["failed"].append({"cloid": row["cloid"],
                                             "reason": "venue refused cancel"})
                    continue
                # Every non-terminal state has a `cancelled` edge (intent/checked/
                # submitted included): a kill reaches an in-flight order, not just a
                # resting one — one conditional UPDATE + event per row.
                await om.transition(pool, row["id"], "cancelled", reason=reason,
                                    payload={"actor": actor, "cloid": row["cloid"],
                                             "from_state": row["state"]})
                report["cancelled"].append(row["cloid"])
            if (row["order_role"] == "entry" and not row["reduce_only"]
                    and row["stop_price"] and Decimal(row["filled_size"] or 0) > 0):
                holding.append(row["id"])
        except (om.IllegalTransition, VenueError) as e:
            report["failed"].append({"cloid": snap["cloid"], "reason": str(e)})
    # A partially filled entry that has just been cancelled still leaves a position,
    # and this pass may have cancelled its stop: the reduce-only stop is re-placed to
    # the size that actually filled, after every cancel has landed.
    for order_id in holding:
        await _sync_stop(pool, venue, order_id, network=network, run_id=None, actor=actor)
    await venue.aclose()
    async with pool.acquire() as conn:
        await audit(conn, actor=actor, actor_type="operator", action="kill_cancel_pass",
                    network=network, payload={"cancelled": len(report["cancelled"]),
                                              "failed": len(report["failed"]),
                                              "skipped": len(report["skipped"]),
                                              "reason": reason})
    return report


async def resolve_order(pool: asyncpg.Pool, order_id: UUID, *, state: str, reason: str,
                        actor: str = "operator") -> dict:
    """Operator resolution of ONE locally-diverged order. LOCAL ONLY — no venue write.

    This is the explicit escape hatch for a divergence the executor alone cannot
    untangle (live: a testnet IOC acked filled while the venue knew no such oid, so a
    phantom long and a fabricated fill were left behind). It:

    * terminalises the row through the state machine (`--state` terminal only), and
      allows a `filled` row to be expired because the venue denies the fill;
    * removes ONLY the fabricated `<cloid>:N` fill rows this executor invented from
      an ack aggregate — a venue tid is the venue's record and is never deleted;
    * reverses the position by exactly what those fabricated rows moved, never past
      zero (correcting a phantom long must not manufacture a short);
    * writes the order event (inside the transition transaction) and an audit entry.

    `--reason` is mandatory: every resolution is audited with who, what and why.
    """
    target = (state or "").strip()
    if target not in ("expired", "cancelled", "rejected"):
        raise ValueError(f"resolve state must be expired|cancelled|rejected, got {state!r}")
    if not (reason or "").strip():
        raise ValueError("a resolution requires --reason: it is audited, never silent")
    row = await pool.fetchrow(
        """SELECT id, run_id, network, cloid, symbol, side, state, filled_size
             FROM orders WHERE id=$1""", order_id)
    if row is None:
        raise KeyError(f"no order {order_id}")
    # The requested move must be a legal edge for THIS row: a terminal row has none
    # (nothing to resolve), and only `filled -> expired` may undo a denied fill.
    if target not in om.TRANSITIONS.get(row["state"], set()):
        raise om.IllegalTransition(
            f"order {order_id}: cannot resolve {row['state']} -> {target}")

    await om.transition(pool, order_id, target, reason=reason,
                        payload={"actor": actor, "cloid": row["cloid"], "reason": reason,
                                 "from_state": row["state"],
                                 "filled_size_before": str(row["filled_size"]),
                                 "note": "operator resolution; no venue write"},
                        drop_fabricated_for=row["cloid"], clamp_fabricated=True)

    after = await pool.fetchrow(
        """SELECT state, filled_size,
                  (SELECT count(*) FROM fills WHERE order_id = o.id) AS fills
             FROM orders o WHERE o.id=$1""", order_id)
    position = await pool.fetchval(
        "SELECT size FROM positions WHERE network=$1 AND symbol=$2",
        row["network"], row["symbol"])
    out = {"order_id": str(order_id), "from_state": row["state"],
           "state": after["state"], "cloid": row["cloid"],
           "filled_size_before": str(row["filled_size"]),
           "filled_size_after": str(after["filled_size"]),
           "fills_remaining": after["fills"],
           "position_after": str(position) if position is not None else "0",
           "reason": reason, "actor": actor}
    async with pool.acquire() as conn:
        await audit(conn, actor=actor, actor_type="operator", action="order_resolved",
                    network=row["network"], run_id=row["run_id"], order_id=order_id,
                    payload=out)
    return out


async def _main(args: argparse.Namespace) -> None:
    from app.db import init_db

    network = args.network or settings.network
    pool = await init_db()
    try:
        if args.resolve_order:
            out = await resolve_order(pool, UUID(args.resolve_order),
                                      state=args.state, reason=args.reason or "")
        else:
            out = await reconcile(pool, network)
        print(json.dumps(out, indent=2, default=str))
    finally:
        await pool.close()


def main() -> None:
    ap = argparse.ArgumentParser(description="Reconcile local orders against the venue")
    ap.add_argument("--network", default=None,
                    help="paper | testnet | mainnet (default: NETWORK setting)")
    ap.add_argument("--resolve-order", default=None, metavar="ORDER_ID",
                    help="operator resolution of ONE diverged order (local only)")
    ap.add_argument("--state", default="expired",
                    choices=["expired", "cancelled", "rejected"],
                    help="terminal state for --resolve-order (default: expired)")
    ap.add_argument("--reason", default=None,
                    help="why this order is being resolved (required, audited)")
    args = ap.parse_args()
    asyncio.run(_main(args))


if __name__ == "__main__":
    main()
