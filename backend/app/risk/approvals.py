"""Approval tickets.

Two invariants the executor depends on:

* **One winner.** A decision is claimed with a single conditional UPDATE
  (`WHERE intent_id=$1 AND status='pending' RETURNING *`); a second caller —
  a double click, a retry, two executors — gets zero rows and loses. No
  read-then-write window.
* **Edited tickets are terminal.** `edit` closes the original ticket and, if the
  re-gate passes on the new notional, opens a NEW pending ticket for a NEW
  intent_id (one more explicit confirm). The new intent is persisted as
  `agent_outputs(stage='intent_edited')`, which `load_intent` treats as
  authoritative.

Nothing here can raise a limit: the gate re-runs against config on every edit and
the executor re-gates again before submitting.
"""
import json
from decimal import Decimal
from uuid import UUID, uuid4

import asyncpg

from app.config import settings
from app.contracts import GateMode, GateVerdict, OrderIntent
from app.risk.audit import audit
from app.risk.gate import gate

INTENT_STAGES = ("intent", "intent_resized", "intent_edited")
ACTION_LIMITS_NOTE = "operator edit re-gates: config always wins"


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
    """The authoritative intent artifact for a run.

    `intent` is what the trader emitted; `intent_resized` is the PM's sizing delta;
    `intent_edited` is an operator's re-sized intent. The newest full intent wins,
    then the newest resize NEWER than it — an operator edit therefore never
    inherits a stale PM resize.
    """
    rows = await pool.fetch(
        """SELECT stage, content FROM agent_outputs
            WHERE run_id=$1 AND stage = ANY($2::text[])
            ORDER BY created_at DESC, id DESC""", run_id, list(INTENT_STAGES))
    if not rows:
        raise ApprovalError(f"no intent artifact for run {run_id}")
    base: OrderIntent | None = None
    for r in rows:  # newest first
        c = json.loads(r["content"]) if isinstance(r["content"], str) else r["content"]
        if "notional_usd" in c and "thesis" in c:
            base = OrderIntent.model_validate(c)
            break  # a resize delta alone is not an intent; keep scanning
    if base is None:
        raise ApprovalError(f"no full intent artifact for run {run_id}")

    resize = await pool.fetchrow(
        """SELECT res.content FROM agent_outputs res
             JOIN agent_outputs base
               ON base.run_id = res.run_id
              AND base.stage = ANY('{intent,intent_edited}')
            WHERE res.run_id=$1 AND res.stage='intent_resized'
              AND res.created_at > base.created_at
            ORDER BY res.created_at DESC, res.id DESC LIMIT 1""", run_id)
    if resize is not None and resize["content"]:
        c = json.loads(resize["content"]) if isinstance(resize["content"], str) \
            else resize["content"]
        if c.get("final_notional_usd"):
            base = base.model_copy(
                update={"notional_usd": Decimal(str(c["final_notional_usd"]))})
    return base


def _row(r: asyncpg.Record) -> dict:
    return {k: (str(v) if isinstance(v, Decimal) else
                v.isoformat() if hasattr(v, "isoformat") else v)
            for k, v in dict(r).items()}


async def claim(pool: asyncpg.Pool, intent_id: UUID, run_id: UUID, *,
                mode: GateMode, actor: str = "executor",
                actor_type: str = "system") -> dict | None:
    """Atomically take ownership of this intent's one execution slot.

    Approval mode: the ticket must already be `approved` by an operator (the
    executor never approves its own ticket); the claim is one conditional UPDATE
    on `claimed_at` so exactly one caller wins. Auto mode: the row is created and
    claimed in the same statement (ON CONFLICT DO NOTHING).

    Returns the claimed ticket row, or None if another caller already won.
    """
    async with pool.acquire() as conn:
        async with conn.transaction():
            if mode == GateMode.AUTO:
                row = await conn.fetchrow(
                    """INSERT INTO approvals (intent_id, run_id, status, decided_by,
                                              decided_at, claimed_at)
                       VALUES ($1,$2,'approved',$3,now(),now())
                       ON CONFLICT (intent_id) DO NOTHING RETURNING *""",
                    intent_id, run_id, actor)
            else:
                row = await conn.fetchrow(
                    """UPDATE approvals SET claimed_at=now()
                        WHERE intent_id=$1 AND status='approved' AND claimed_at IS NULL
                        RETURNING *""", intent_id)
            if row is None:
                return None
            await audit(conn, actor=actor, actor_type=actor_type,
                        action="approval_claimed", network=settings.network,
                        run_id=run_id, payload={"intent_id": str(intent_id),
                                                "mode": mode.value})
            return _row(row)


async def ticket_status(pool: asyncpg.Pool, intent_id: UUID) -> str | None:
    return await pool.fetchval("SELECT status FROM approvals WHERE intent_id=$1", intent_id)


async def release(pool: asyncpg.Pool, intent_id: UUID, *, run_id: UUID | None = None,
                  actor: str = "executor", reason: str = "execution_refused") -> bool:
    """Give back a claim taken by `claim()` when nothing ever reached the venue.

    A claim is a lease on one execution, not a verdict: a refusal before submit (a
    re-gate reject, a kill engage, a network mismatch, a PM reject) leaves the ticket
    `approved` with `claimed_at` cleared so an operator can retry. Every release is
    audited. Never called after a submit — the order row owns the attempt from then
    on, and a second claim must never produce a second venue order.
    """
    async with pool.acquire() as conn:
        async with conn.transaction():
            freed = await conn.fetchval(
                """UPDATE approvals SET claimed_at=NULL
                    WHERE intent_id=$1 AND status='approved' AND claimed_at IS NOT NULL
                  RETURNING 1""", intent_id)
            if not freed:
                return False
            await audit(conn, actor=actor, actor_type="system",
                        action="approval_claim_released", network=settings.network,
                        run_id=run_id,
                        payload={"intent_id": str(intent_id), "reason": reason})
            return True


async def decide(pool: asyncpg.Pool, intent_id: UUID, *, action: str,
                 notional: Decimal | None = None, actor: str = "operator",
                 actor_type: str = "operator") -> dict:
    """Operator decision on a pending ticket. Exactly one caller can decide."""
    if action not in ("approve", "reject", "edit"):
        raise ApprovalError(f"unknown action {action}")
    if action == "edit" and notional is None:
        raise ApprovalError("edit requires a new notional")

    network = settings.network
    status = {"approve": "approved", "reject": "rejected", "edit": "edited"}[action]
    async with pool.acquire() as conn:
        async with conn.transaction():
            closed = await conn.fetchrow(
                """UPDATE approvals SET status=$2, edited_notional=$3, decided_by=$4,
                          decided_at=now()
                    WHERE intent_id=$1 AND status='pending' RETURNING *""",
                intent_id, status, notional, actor)
            if closed is None:
                exists = await conn.fetchval(
                    "SELECT status FROM approvals WHERE intent_id=$1", intent_id)
                raise ApprovalError(
                    f"no pending ticket for intent {intent_id}"
                    + (f" (already {exists})" if exists else ""))
            await audit(conn, actor=actor, actor_type=actor_type,
                        action=f"approval_{action}", network=network,
                        run_id=closed["run_id"],
                        payload={"intent_id": str(intent_id),
                                 "notional": str(notional) if notional is not None else None,
                                 "note": ACTION_LIMITS_NOTE if action == "edit" else None})

    if action != "edit":
        return {"approval": _row(closed)}

    # Edit: re-gate the new notional as a NEW intent, then require one more confirm.
    original = await load_intent(pool, closed["run_id"])
    edited = original.model_copy(update={"intent_id": uuid4(), "notional_usd": notional})
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO agent_outputs (run_id, role, stage, model, content)
               VALUES ($1,'operator','intent_edited','operator',$2::jsonb)""",
            edited.run_id, json.dumps(edited.model_dump(), default=str))
    verdict = await gate(pool, edited, actor=actor, actor_type=actor_type)
    if verdict.verdict == "reject":
        return {"approval": _row(closed), "intent_id": str(edited.intent_id),
                "verdict": verdict.model_dump(mode="json"), "new_ticket": False,
                "note": "edited notional rejected by the gate; no new ticket opened"}
    await create_pending(pool, verdict)
    return {"approval": _row(closed), "intent_id": str(edited.intent_id),
            "verdict": verdict.model_dump(mode="json"), "new_ticket": True,
            "note": "edited intent gated pass; new pending ticket needs one more confirm"}


__all__ = ["ACTION_LIMITS_NOTE", "ApprovalError", "claim", "create_pending", "decide",
           "load_intent", "release"]
