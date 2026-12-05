"""Approval tickets. A PASS verdict in approval mode (the default) leaves a
pending row an operator must decide; auto mode skips the row (the gate has still
fully gated and audited). An operator edit re-runs the gate on the new notional
— the approval surface can never raise a limit, config always wins.
"""
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

import asyncpg

from app.config import settings
from app.contracts import GateMode, GateVerdict, OrderIntent
from app.risk.audit import audit
from app.risk.gate import gate

ACTION_LIMITS_NOTE = "no execution in C3: C4 executes approved intents"


class ApprovalError(Exception):
    pass


async def create_pending(pool: asyncpg.Pool, verdict: GateVerdict) -> None:
    """After a pass verdict in approval mode: open the operator ticket."""
    if verdict.mode != GateMode.APPROVAL:
        return  # auto mode: still fully gated + audited by the gate itself
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                "INSERT INTO approvals (intent_id, run_id, status) VALUES ($1,$2,'pending')",
                verdict.intent_id, verdict.run_id)
            await audit(conn, actor="system", actor_type="system",
                        action="approval_pending", network=verdict.network.value,
                        run_id=verdict.run_id,
                        payload={"intent_id": str(verdict.intent_id)})


async def load_intent(pool: asyncpg.Pool, run_id: UUID) -> OrderIntent:
    """The intent artifact the pipeline persisted (agent_outputs stage='intent',
    CONTRACTS has no intents table)."""
    content = await pool.fetchval(
        "SELECT content FROM agent_outputs WHERE run_id=$1 AND stage='intent'", run_id)
    if content is None:
        raise ApprovalError(f"no intent artifact for run {run_id}")
    return OrderIntent.model_validate_json(content)


def _row(r: asyncpg.Record) -> dict:
    return {k: (str(v) if isinstance(v, Decimal) else
                v.isoformat() if hasattr(v, "isoformat") else v)
            for k, v in dict(r).items()}


async def decide(pool: asyncpg.Pool, intent_id: UUID, *, action: str,
                 notional: Decimal | None = None, actor: str = "operator",
                 actor_type: str = "operator") -> dict:
    """Operator decision on a pending ticket. `edit` re-gates with the new
    notional; a reject leaves the ticket pending and returns the verdict —
    nothing here can push an order past the configured limits."""
    approval = await pool.fetchrow(
        "SELECT * FROM approvals WHERE intent_id=$1", intent_id)
    if approval is None:
        raise ApprovalError(f"no approval ticket for intent {intent_id}")
    if approval["status"] != "pending":
        raise ApprovalError(f"ticket already {approval['status']}")

    network = settings.network
    now = datetime.now(tz=UTC)
    if action == "edit":
        if notional is None:
            raise ApprovalError("edit requires a new notional")
        intent = await load_intent(pool, approval["run_id"])
        verdict = await gate(pool, intent.model_copy(update={"notional_usd": notional}),
                             actor=actor, actor_type=actor_type)
        if verdict.verdict == "reject":
            # config wins: ticket stays pending, the rejected verdict is on record
            return {"approval": _row(approval), "verdict": verdict.model_dump(mode="json"),
                    "note": "edited notional rejected by the gate; ticket still pending"}
        await pool.execute(
            """UPDATE approvals SET status='edited', edited_notional=$2, decided_by=$3,
               decided_at=$4 WHERE intent_id=$1""",
            intent_id, notional, actor, now)
    elif action == "approve":
        await pool.execute(
            "UPDATE approvals SET status='approved', decided_by=$2, decided_at=$3 "
            "WHERE intent_id=$1", intent_id, actor, now)
    elif action == "reject":
        await pool.execute(
            "UPDATE approvals SET status='rejected', decided_by=$2, decided_at=$3 "
            "WHERE intent_id=$1", intent_id, actor, now)
    else:
        raise ApprovalError(f"unknown action {action}")

    async with pool.acquire() as conn:
        await audit(conn, actor=actor, actor_type=actor_type,
                    action=f"approval_{action}", network=network,
                    run_id=approval["run_id"],
                    payload={"intent_id": str(intent_id),
                             "notional": str(notional) if notional is not None else None,
                             "note": ACTION_LIMITS_NOTE if action == "approve" else None})
    fresh = await pool.fetchrow("SELECT * FROM approvals WHERE intent_id=$1", intent_id)
    return {"approval": _row(fresh)}
