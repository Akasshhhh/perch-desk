"""Recovery entry point: pull the venue's truth for every non-terminal order.

`python -m app.exec.recover [--network paper|testnet|mainnet] [--order-id <id>]`

One pass, on demand — no background loop in the API (a poller that moves orders on
its own is a second writer nothing asked for). Each `submitted` / `acknowledged` /
`partially_filled` row goes through the same `ingest_order` the timeout recovery
and the kill pass use: the venue's status AND fills decide, the local row follows,
the position moves with the fills, and a filled entry's stop is resized. Nothing is
resubmitted and no row is expired here. The venue is opened READ-ONLY: a missing
stop is recorded, not sent (that write is `--ensure-stop`'s explicit job).
"""
import argparse
import asyncio
import json
from uuid import UUID

import asyncpg

from app.config import settings
from app.exec import orders as om
from app.exec.venue import build_venue


async def recover_orders(pool: asyncpg.Pool, network: str, *, venue=None,
                         order_id: UUID | None = None,
                         actor: str = "operator") -> list[dict]:
    """Ingest every non-terminal order for `network`; return one report row each."""
    from app.exec.runner import ingest_order

    if order_id is not None:
        rows = await pool.fetch(
            """SELECT id, cloid, state FROM orders
                WHERE id=$1 AND network=$2 AND state <> ALL($3::text[])""",
            order_id, network, sorted(om.TERMINAL))
    else:
        rows = await pool.fetch(
            """SELECT id, cloid, state FROM orders
                WHERE network=$1 AND state <> ALL($2::text[]) ORDER BY created_at""",
            network, sorted(om.TERMINAL))
    report: list[dict] = []
    if not rows:
        return report
    if venue is None:
        venue = build_venue(network, read_only=True)
    try:
        for row in rows:
            try:
                out = await ingest_order(pool, row["id"], venue=venue, actor=actor)
                report.append({"order_id": str(row["id"]), "cloid": row["cloid"],
                               "state_before": row["state"], "status": out.status,
                               "state_after": out.state, "filled_size": out.filled_size,
                               "reason": out.reason})
            except Exception as e:  # noqa: BLE001 — one row must not abort the pass
                report.append({"order_id": str(row["id"]), "cloid": row["cloid"],
                               "state_before": row["state"], "status": "error",
                               "error": f"{type(e).__name__}: {e}"})
    finally:
        await venue.aclose()
    return report


async def _main() -> None:
    from app import logs
    from app.db import init_db

    ap = argparse.ArgumentParser(
        description="Ingest the venue's state/fills for every non-terminal order")
    ap.add_argument("--network", default=None,
                    help="paper | testnet | mainnet (default: NETWORK setting)")
    ap.add_argument("--order-id", default=None, help="recover ONE order")
    ap.add_argument("--actor", default="operator")
    args = ap.parse_args()
    logs.setup()
    network = args.network or settings.network
    pool = await init_db()
    try:
        report = await recover_orders(
            pool, network, order_id=UUID(args.order_id) if args.order_id else None,
            actor=args.actor)
        print(json.dumps({"network": network, "recovered": report}, indent=2,
                         default=str))
    finally:
        await pool.close()


def main() -> None:
    asyncio.run(_main())


if __name__ == "__main__":
    main()


__all__ = ["recover_orders"]
