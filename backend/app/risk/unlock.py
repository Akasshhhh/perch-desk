"""Operator-only network unlock with a TTL — plain SQL, zero LLM.

`config/risk.mainnet.yaml` sets `locked: true`, which is the hard floor: gate
check 2 passes only while a NON-EXPIRED row exists here. The static flag can
never be flipped by code, an agent, or a chat message; only an operator holding
OPERATOR_PASSWORD writes a row (audited), and the row expires on its own.
"""
from datetime import UTC, datetime, timedelta

import asyncpg

from app.config import settings
from app.risk.audit import audit


class UnlockError(RuntimeError):
    pass


async def is_unlocked(pool: asyncpg.Pool, network: str,
                      now: datetime | None = None) -> bool:
    now = now or datetime.now(tz=UTC)
    return bool(await pool.fetchval(
        "SELECT EXISTS (SELECT 1 FROM network_unlocks WHERE network=$1 AND expires_at > $2)",
        network, now))


async def unlock(pool: asyncpg.Pool, network: str, *, actor: str,
                 confirm: str, ttl_min: int | None = None) -> dict:
    """Write an unlock window. `confirm` must be the literal phrase; the operator
    password is checked at the API boundary, never stored."""
    if confirm != f"UNLOCK {network.upper()}":
        raise UnlockError(f'confirm must be exactly "UNLOCK {network.upper()}"')
    ttl = ttl_min if ttl_min is not None else settings.mainnet_unlock_ttl_min
    expires = datetime.now(tz=UTC) + timedelta(minutes=ttl)
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                "INSERT INTO network_unlocks (network, unlocked_by, expires_at) "
                "VALUES ($1,$2,$3)", network, actor, expires)
            await audit(conn, actor=actor, actor_type="operator", action="unlock",
                        network=network, payload={"expires_at": expires.isoformat(),
                                                  "ttl_min": ttl})
    return {"network": network, "unlocked_by": actor, "expires_at": expires.isoformat()}


__all__ = ["UnlockError", "is_unlocked", "unlock"]
