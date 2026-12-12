"""Kill switch — plain SQL, no LLM, no market data, no API dependency.

engage: blocks every new order for the network (the gate reads this row) and
records the flatten flag for the execution layer. re-arm: the explicit
operator-only action that unblocks trading. Both write the append-only audit log.

Cancellation boundary (C4):
  * `engage(cancel_apply=True)` runs a cancellation pass through `app/exec`.
  * Paper: cancelling IS local state, so the pass transitions the rows.
  * Testnet/mainnet: real venue cancels happen ONLY when an operator explicitly
    asks (`--apply` or `cancel_apply=True`). The HTTP kill route never passes it,
    so a chat/agent-engaged kill blocks trading but cannot move funds by itself.
  * Positions are never flattened here; flatten stays an explicit venue-ops action.

CLI (works while the API is down): python -m app.risk.kill --engage [--flatten]
[--apply] --reason <text>   /   python -m app.risk.kill --re-arm --reason <text>.
"""
import argparse
import asyncio
import json

import asyncpg

from app import alerts
from app.config import settings
from app.db import init_db
from app.risk.audit import audit


async def engage(pool: asyncpg.Pool, network: str, *, actor: str, reason: str,
                  flatten: bool = False, actor_type: str = "operator",
                  cancel_apply: bool = False) -> dict | None:
    """Block new orders for `network` (idempotent; every call is audited)."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                """INSERT INTO kill_switch
                       (network, engaged, flatten, engaged_at, engaged_by, reason)
                   VALUES ($1, true, $2, now(), $3, $4)
                   ON CONFLICT (network) DO UPDATE SET engaged=true, flatten=$2,
                     engaged_at=now(), engaged_by=$3, reason=$4, updated_at=now()""",
                network, flatten, actor, reason)
            await audit(conn, actor=actor, actor_type=actor_type,
                        action="kill_switch_engage", network=network,
                        payload={"flatten": flatten, "reason": reason,
                                 "cancel_apply": cancel_apply})
    # The block is committed and audited; an undeliverable alert changes nothing.
    await alerts.notify("kill_switch", reason, network=network, actor=actor,
                        flatten=flatten)
    if not cancel_apply:
        return None
    # Lazy import: exec imports the risk package, so the dependency stays one-way.
    try:
        from app.exec.reconcile import cancel_open_orders

        return await cancel_open_orders(pool, network, apply=True, actor=actor,
                                        reason=f"kill_switch: {reason}")
    except Exception as e:  # noqa: BLE001 — the block above is already committed
        return {"network": network, "apply": True, "error": f"{type(e).__name__}: {e}",
                "note": "orders are blocked; the cancel pass failed and must be re-run"}


async def re_arm(pool: asyncpg.Pool, network: str, *, actor: str, reason: str,
                 actor_type: str = "operator") -> None:
    """Operator-only unblock. C5 adds the session check; no agent/chat path
    reaches here in C3."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                "UPDATE kill_switch SET engaged=false, flatten=false, updated_at=now() "
                "WHERE network=$1", network)
            await audit(conn, actor=actor, actor_type=actor_type,
                        action="kill_switch_re_arm", network=network,
                        payload={"reason": reason})


async def is_engaged(pool: asyncpg.Pool, network: str) -> bool:
    return bool(await pool.fetchval(
        "SELECT engaged FROM kill_switch WHERE network=$1", network))


async def state(pool: asyncpg.Pool, network: str) -> dict:
    row = await pool.fetchrow(
        "SELECT network, engaged, flatten, engaged_at, engaged_by, reason, updated_at "
        "FROM kill_switch WHERE network=$1", network)
    if row is None:
        return {"network": network, "engaged": False, "flatten": False,
                "engaged_at": None, "engaged_by": None, "reason": None,
                "updated_at": None}
    return {k: (v.isoformat() if hasattr(v, "isoformat") else v)
            for k, v in dict(row).items()}


async def _run(args: argparse.Namespace) -> None:
    network = args.network or settings.network
    pool = await init_db()
    try:
        cancelled = None
        if args.engage:
            cancelled = await engage(pool, network, actor="operator",
                                     reason=args.reason, flatten=args.flatten,
                                     cancel_apply=args.apply)
        else:
            await re_arm(pool, network, actor="operator", reason=args.reason)
        out = await state(pool, network)
        if cancelled is not None:
            out["cancel_pass"] = cancelled
        print(json.dumps(out, indent=2))
    finally:
        await pool.close()


def main() -> None:
    ap = argparse.ArgumentParser(description="Engage or re-arm the kill switch")
    ap.add_argument("--engage", action="store_true", help="block new orders")
    ap.add_argument("--flatten", action="store_true",
                    help="also flag positions to be flattened (venue-ops action)")
    ap.add_argument("--apply", action="store_true",
                    help="also cancel open orders: paper transitions locally, "
                         "testnet/mainnet really cancels on the venue (operator only)")
    ap.add_argument("--re-arm", dest="re_arm", action="store_true",
                    help="operator-only unblock")
    ap.add_argument("--reason", required=True, help="why — recorded in the audit log")
    ap.add_argument("--network", default=None,
                    help="default: NETWORK setting (paper by default)")
    args = ap.parse_args()
    if not args.engage and not args.re_arm:
        ap.error("need --engage or --re-arm")
    if args.engage and args.re_arm:
        ap.error("--engage and --re-arm are mutually exclusive")
    if args.apply and not args.engage:
        ap.error("--apply only makes sense with --engage")
    asyncio.run(_run(args))


if __name__ == "__main__":
    main()
