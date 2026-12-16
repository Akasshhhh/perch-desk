"""Restart reconciliation: diffs local orders AND positions against the venue,
never overwrites.

Every run writes one `reconciliations` row with what it saw: order diffs
(`local_only`, `venue_only`, `state_mismatch`, `size_mismatch`), position diffs
(`position_mismatch`, `local_position_only`, `venue_position_only`) and fill diffs
(`fill_mismatch`: local `filled_size` vs the venue's own fills, per order). An operator
resolves; the executor never "fixes" a local record silently. `resolve_positions`
is that explicit, audited path for positions.

Also the cloid recovery scan: a local order that never reached a terminal state
is looked up on the venue BY CLOID before the executor would consider a new
attempt (B5), and `cancel_open_orders` gives the kill switch a venue handle (B12).

CLI: python -m app.exec.reconcile --network testnet
     python -m app.exec.reconcile --resolve-order <order_id> --state expired \
            --reason venue_unknown_after_ack
     python -m app.exec.reconcile --network testnet --adopt-positions \
            --reason venue_dust_after_rejected_ack
"""
import argparse
import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

import asyncpg

from app.config import settings
from app.exec import orders as om
from app.exec.hyperliquid import parse_order_status
from app.exec.venue import SubmitTimeout, Venue, VenueError, build_venue
from app.risk.audit import audit

READ_ONLY = True  # reconcile never writes venue state; --cancel-dry-run only reads


def _dec(v) -> Decimal | None:
    if v is None or v == "":
        return None
    try:
        return Decimal(str(v))
    except (TypeError, ValueError, ArithmeticError):
        return None


async def _venue_open(venue: Venue) -> dict[str, dict]:
    """Open venue orders keyed by cloid, falling back to oid."""
    out: dict[str, dict] = {}
    for o in await venue.open_orders():
        key = o.get("cloid") or str(o.get("oid"))
        out[key] = o
    return out


async def venue_open_keys(venue: Venue) -> set[str]:
    """Every cloid AND oid the venue currently holds open (string form), so a local
    row can be matched by either identity it recorded."""
    keys: set[str] = set()
    for o in await venue.open_orders():
        if o.get("cloid"):
            keys.add(str(o["cloid"]))
        if o.get("oid") is not None:
            keys.add(str(o["oid"]))
    return keys


async def _venue_positions(venue: Venue) -> dict[str, dict]:
    """Venue positions keyed by symbol, size as Decimal. Zero-size rows are kept
    here (a venue may report a flat position) and filtered by the callers."""
    out: dict[str, dict] = {}
    for p in await venue.positions():
        sz = _dec(p.get("size"))
        if sz is None or not p.get("symbol"):
            continue
        out[p["symbol"]] = {**p, "size": sz}
    return out


def _fill_time(f: dict) -> datetime | None:
    """Venue fill timestamp -> aware datetime (ms epoch or ISO string), if present."""
    raw = f.get("time", f.get("ts"))
    if raw is None:
        return None
    try:
        if isinstance(raw, datetime):
            return raw if raw.tzinfo else raw.replace(tzinfo=UTC)
        if isinstance(raw, (int, float)) or (
                isinstance(raw, str) and raw.replace(".", "", 1).isdigit()):
            num = float(raw)
            if num > 1e12:
                num /= 1000.0
            return datetime.fromtimestamp(num, tz=UTC)
        if isinstance(raw, str):
            return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (TypeError, ValueError, OSError, OverflowError):
        return None
    return None


async def _venue_fills_by_key(venue: Venue, *,
                              since: datetime | None = None) -> dict[str, Decimal] | None:
    """Venue fills summed per oid/cloid, bounded to `since` when the fill has a
    timestamp (a test double that omits time is always included). None when the
    venue has no fills feed to ask."""
    fn = getattr(venue, "fills", None)
    if fn is None:
        return None
    out: dict[str, Decimal] = {}
    for f in await fn() or []:
        if since is not None:
            ts = _fill_time(f)
            if ts is not None and ts < since:
                continue
        key = str(f.get("oid") or f.get("cloid") or "")
        sz = _dec(f.get("sz") or f.get("size"))
        if key and sz is not None and sz > 0:
            out[key] = out.get(key, Decimal(0)) + sz
    return out


async def _fill_diffs(pool: asyncpg.Pool, network: str,
                      venue: dict[str, Decimal], *,
                      since: datetime | None = None) -> list[dict]:
    """Local `filled_size` vs the venue's own fills, per order. Report only.

    The third ledger: orders and positions can agree while a locally fabricated ack
    aggregate still claims size the venue never traded (live: a 0.00001 BTC fill the
    venue had no record of), or while a row expired locally after a read the venue
    never agreed with (live: an agent address in ACCOUNT_ADDRESS). Both directions
    are reported. Bounded on BOTH sides to the same recent window — `user_fills` is
    a window, so an old fill is not evidence of a mismatch against today's rows.

    Orders that filled locally AND orders that reached the venue are compared: a row
    with `filled_size` 0 is a real divergence when the venue traded it, and only the
    oid side of the mapping can show which local order that was.
    """
    local = await pool.fetch(
        """SELECT cloid, venue_oid, symbol, filled_size FROM orders
            WHERE network=$1 AND (filled_size > 0 OR venue_oid IS NOT NULL)
              AND updated_at > $2""", network, since or datetime.min.replace(tzinfo=UTC))
    out: list[dict] = []
    matched: set[str] = set()
    for r in local:
        keys = [k for k in (str(r["venue_oid"]), str(r["cloid"])) if k in venue]
        matched.update(keys)
        local_size = _dec(r["filled_size"]) or Decimal(0)
        venue_size = venue[keys[0]] if keys else Decimal(0)
        if venue_size != local_size:
            out.append({"cloid": r["cloid"], "oid": r["venue_oid"],
                        "symbol": r["symbol"], "local_size": str(local_size),
                        "venue_size": str(venue_size)})
    for key, size in venue.items():
        if key not in matched:
            out.append({"cloid": None if key.isdigit() else key, "oid": key,
                        "symbol": None, "local_size": "0", "venue_size": str(size)})
    return out


def _position_diffs(local: dict[str, Decimal], venue: dict[str, Decimal]) -> dict:
    """Local vs venue signed size per symbol. Zero on either side = flat = ignored."""
    local = {s: v for s, v in local.items() if v != 0}
    venue = {s: v for s, v in venue.items() if v != 0}
    out = {"position_mismatch": [], "local_position_only": [], "venue_position_only": []}
    for sym, lsz in local.items():
        vsz = venue.get(sym)
        if vsz is None:
            out["local_position_only"].append({"symbol": sym, "local_size": str(lsz)})
        elif vsz != lsz:
            out["position_mismatch"].append(
                {"symbol": sym, "local_size": str(lsz), "venue_size": str(vsz)})
    for sym, vsz in venue.items():
        if sym not in local:
            out["venue_position_only"].append({"symbol": sym, "venue_size": str(vsz)})
    return out


async def _unprotected(pool: asyncpg.Pool, network: str,
                       held: set[str], position_sizes: dict[str, Decimal]) -> list[dict]:
    """Filled entries whose protective stop is NOT on the venue. Report only.

    A local stop row with a non-terminal state is a claim; the venue's open orders
    are the fact. Same for an entry with no stop row at all (the live case: the
    venue rejected the stop and nothing was re-placed). Only symbols with an open
    position are considered — a closed position needs no protection.
    """
    open_pos = {s for s, sz in position_sizes.items() if sz != 0}
    if not open_pos:
        return []
    entries = await pool.fetch(
        """SELECT id, symbol, cloid, filled_size, stop_price FROM orders
            WHERE network=$1 AND order_role='entry' AND state='filled'
              AND stop_price IS NOT NULL AND filled_size > 0
              AND symbol = ANY($2::text[])""", network, sorted(open_pos))
    stops = await pool.fetch(
        """SELECT parent_order_id, cloid, venue_oid FROM orders
            WHERE network=$1 AND order_role='stop'
              AND state <> ALL($2::text[])""", network, sorted(om.TERMINAL))
    protected = {s["parent_order_id"] for s in stops
                 if str(s["cloid"]) in held or str(s["venue_oid"]) in held}
    return [{"order_id": str(e["id"]), "cloid": e["cloid"], "symbol": e["symbol"],
             "filled_size": str(e["filled_size"]), "stop_price": str(e["stop_price"])}
            for e in entries if e["id"] not in protected]


async def reconcile(pool: asyncpg.Pool, network: str,
                    venue: Venue | None = None) -> dict:
    """Diff local vs venue for `network`, persist the report, return it."""
    started = datetime.now(tz=UTC)
    diffs: dict = {"local_only": [], "venue_only": [], "state_mismatch": [],
                   "size_mismatch": [], "position_mismatch": [],
                   "local_position_only": [], "venue_position_only": [],
                   "fill_mismatch": [], "unprotected": []}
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
        # Positions are a second ledger: an order set can match while a phantom local
        # position survives (live: local BTC 0.00001 vs a flat venue).
        local_pos = {r["symbol"]: _dec(r["size"]) or Decimal(0) for r in await pool.fetch(
            "SELECT symbol, size FROM positions WHERE network=$1", network)}
        venue_pos = {s: p["size"] for s, p in (await _venue_positions(venue)).items()}
        diffs.update(_position_diffs(local_pos, venue_pos))
        # A filled entry's protective stop is a venue fact, not a local row: report
        # one that is missing (held = the venue's open cloids/oids). Paper has no
        # external ledger, so it is exempt.
        if getattr(venue, "verify_ack", False):
            diffs["unprotected"] = await _unprotected(
                pool, network, await venue_open_keys(venue), local_pos)
        # Fills are the third ledger: a fabricated ack aggregate can survive in
        # `filled_size` after orders and positions agree. Both sides use the same
        # 24h window (user_fills is a recent-fills window, not full history).
        fill_cutoff = datetime.now(tz=UTC) - timedelta(hours=24)
        venue_fills = await _venue_fills_by_key(venue, since=fill_cutoff)
        if venue_fills is not None:
            diffs["fill_mismatch"] = await _fill_diffs(pool, network, venue_fills,
                                                       since=fill_cutoff)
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
    if network == "mainnet":
        # A cancel is a venue WRITE: the same lock the executor and `ensure_stop`
        # honour. Refuse before any client is built or any call is made.
        from app.risk.unlock import is_unlocked

        if not await is_unlocked(pool, network):
            raise VenueError("mainnet is locked: operator unlock required before a "
                             "venue cancel pass")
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
                # A fill can land in the instant the cancel does: ingest AFTER the
                # cancel too, so that fill is applied instead of orphaned behind a
                # `cancelled` row. Ingest may itself terminalise the row (a fill that
                # completed it) — then there is nothing left to cancel.
                await ingest_order(pool, row["id"], venue=venue, actor=actor)
                row = await pool.fetchrow(
                    """SELECT id, cloid, symbol, state, order_role, reduce_only,
                              stop_price, filled_size FROM orders WHERE id=$1""",
                    row["id"])
                if row["state"] in om.TERMINAL:
                    report["skipped"].append(
                        {"cloid": row["cloid"],
                         "reason": f"{row['state']} during the cancel; nothing to cancel"})
                else:
                    # Every non-terminal state has a `cancelled` edge (intent/checked/
                    # submitted included): a kill reaches an in-flight order, not just
                    # a resting one — one conditional UPDATE + event per row.
                    await om.transition(pool, row["id"], "cancelled", reason=reason,
                                        payload={"actor": actor, "cloid": row["cloid"],
                                                 "from_state": row["state"]})
                    report["cancelled"].append(row["cloid"])
            if (row["order_role"] == "entry" and not row["reduce_only"]
                    and row["stop_price"] and Decimal(row["filled_size"] or 0) > 0):
                holding.append(row["id"])
        except om.DuplicateOrder as e:
            # A stop (re)placement lost a uniqueness race. The order rows already
            # hold the outcome, so the pass continues instead of dying mid-way and
            # leaving the rest of the book uncancelled.
            report["skipped"].append({"cloid": snap["cloid"], "reason": f"duplicate: {e}"})
        except (om.IllegalTransition, SubmitTimeout, VenueError) as e:
            report["failed"].append({"cloid": snap["cloid"], "reason": str(e)})
    # A partially filled entry that has just been cancelled still leaves a position,
    # and this pass may have cancelled its stop: the reduce-only stop is re-placed to
    # the size that actually filled, after every cancel has landed. One stop's
    # failure must not abort the others (nor escape the kill that already engaged).
    for order_id in holding:
        try:
            await _sync_stop(pool, venue, order_id, network=network, run_id=None,
                             actor=actor)
        except (om.DuplicateOrder, om.IllegalTransition, SubmitTimeout, VenueError) as e:
            report["failed"].append({"order_id": str(order_id),
                                     "reason": f"stop resync: {type(e).__name__}: {e}"})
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
                        drop_fabricated_for=row["cloid"], clamp_fabricated=True,
                        # audited in the SAME transaction as the resolution
                        audit_entry={"actor": actor, "actor_type": "operator",
                                     "action": "order_resolved",
                                     "network": row["network"], "run_id": row["run_id"],
                                     "order_id": order_id,
                                     "payload": {"cloid": row["cloid"],
                                                 "from_state": row["state"],
                                                 "state": target, "reason": reason,
                                                 "filled_size_before":
                                                     str(row["filled_size"]),
                                                 "note": "no venue write"}})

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
    return out


async def resolve_positions(pool: asyncpg.Pool, network: str, *, reason: str,
                            actor: str = "operator",
                            venue: Venue | None = None) -> dict:
    """Operator adoption of the VENUE's positions into local state. No order write.

    `reconcile` reports a position divergence; this is the explicit, audited way to
    clear it (live: a testnet dust long 0.00001 the venue never held, left behind by
    an ack the venue later denied). For every symbol known locally or on the venue,
    the local row is set to the venue's signed size/entry (insert or update; a
    symbol the venue is flat on is kept at size 0). One `audit_log` entry
    `positions_adopted` carries before/after and the reason. It never places,
    cancels or modifies an order — the venue is only read.
    """
    if not (reason or "").strip():
        raise ValueError("adopting positions requires --reason: it is audited, never silent")
    if network == "paper":
        raise ValueError("paper positions ARE the local ledger; nothing to adopt")
    if venue is None:
        venue = build_venue(network, read_only=READ_ONLY)   # reads only, never a write
    venue_pos = {s: p for s, p in (await _venue_positions(venue)).items()
                 if p["size"] != 0}
    await venue.aclose()
    local = {r["symbol"]: r for r in await pool.fetch(
        "SELECT symbol, size, entry_price FROM positions WHERE network=$1", network)}

    adopted = []
    for sym in sorted(set(local) | set(venue_pos)):
        p = venue_pos.get(sym)
        before = local.get(sym)
        after = {
            "size": p["size"] if p else Decimal(0),
            "entry_price": _dec(p.get("entry_price")) if p else None,
            "mark_price": _dec(p.get("mark_price")) if p else None,
            "unrealized_pnl": _dec(p.get("unrealized_pnl")) if p else None,
            "funding_paid": _dec(p.get("funding_paid")) if p else None,
        }
        unchanged = before is not None and Decimal(before["size"]) == after["size"] and (
            (before["entry_price"] is None and after["entry_price"] is None)
            or (before["entry_price"] is not None and after["entry_price"] is not None
                and Decimal(before["entry_price"]) == after["entry_price"]))
        adopted.append({
            "symbol": sym,
            "before": {"size": str(before["size"]),
                       "entry_price": str(before["entry_price"])} if before else None,
            "after": {k: (str(v) if v is not None else None)
                      for k, v in after.items()},
            "changed": not unchanged,
            "_values": after,
        })

    async with pool.acquire() as conn:
        async with conn.transaction():
            for a in adopted:
                v = a.pop("_values")
                await conn.execute(
                    """INSERT INTO positions (network, symbol, size, entry_price,
                                              mark_price, unrealized_pnl, funding_paid,
                                              updated_at)
                       VALUES ($1,$2,$3,$4,$5,$6,$7,now())
                       ON CONFLICT (network, symbol) DO UPDATE SET
                         size=EXCLUDED.size, entry_price=EXCLUDED.entry_price,
                         mark_price=EXCLUDED.mark_price,
                         unrealized_pnl=EXCLUDED.unrealized_pnl,
                         funding_paid=EXCLUDED.funding_paid, updated_at=now()""",
                    network, a["symbol"], v["size"], v["entry_price"], v["mark_price"],
                    v["unrealized_pnl"], v["funding_paid"])
            await audit(conn, actor=actor, actor_type="operator",
                        action="positions_adopted", network=network,
                        payload={"reason": reason, "adopted": adopted,
                                 "note": "venue positions adopted; no order placed"})
    return {"network": network, "reason": reason, "actor": actor, "adopted": adopted,
            "changed": sum(1 for a in adopted if a["changed"])}


async def _main(args: argparse.Namespace) -> None:
    from app.db import init_db

    network = args.network or settings.network
    pool = await init_db()
    try:
        if args.resolve_order:
            out = await resolve_order(pool, UUID(args.resolve_order),
                                      state=args.state, reason=args.reason or "")
        elif args.adopt_positions:
            out = await resolve_positions(pool, network, reason=args.reason or "")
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
    ap.add_argument("--adopt-positions", action="store_true",
                    help="operator adoption of the venue's positions into local state")
    ap.add_argument("--state", default="expired",
                    choices=["expired", "cancelled", "rejected"],
                    help="terminal state for --resolve-order (default: expired)")
    ap.add_argument("--reason", default=None,
                    help="why this order is being resolved / position adopted "
                         "(required, audited)")
    args = ap.parse_args()
    asyncio.run(_main(args))


if __name__ == "__main__":
    main()
