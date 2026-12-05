"""The ONLY write helper for audit_log. The table rejects UPDATE/DELETE at the DB
level (schema trigger), so history is correct by appending — never edited."""
import json
from typing import Any
from uuid import UUID

import asyncpg


async def audit(db: asyncpg.Pool | asyncpg.Connection, *, actor: str, actor_type: str,
                action: str, network: str, run_id: UUID | None = None,
                order_id: UUID | None = None, payload: dict[str, Any] | None = None) -> None:
    """Append one audit entry. Accepts a pool or a connection so callers can keep
    it inside the same transaction as the write it describes."""
    await db.execute(
        """INSERT INTO audit_log (actor, actor_type, action, network, run_id, order_id, payload)
           VALUES ($1,$2,$3,$4,$5,$6,$7)""",
        actor, actor_type, action, network, run_id, order_id,
        json.dumps(payload, default=str) if payload is not None else None)
