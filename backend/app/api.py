"""FastAPI surface for C1: health, data health, point-in-time market reads.
C3: kill switch, approvals, audit trail.

`as_of` is optional on the HTTP boundary (browsers read "latest"); when omitted the
server passes an explicit `now` into the tools — the tools themselves never
default, so no path can leak future rows.
"""
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field

from app import api_c5, datahealth, logs, tools
from app.chat import api as chat_api
from app.config import settings
from app.db import init_db
from app.exec import api as exec_api
from app.risk import approvals, kill

log = logging.getLogger("api")


class KillSwitchBody(BaseModel):
    engage: bool
    flatten: bool = False
    reason: str = Field(min_length=3)


class ApprovalDecideBody(BaseModel):
    action: Literal["approve", "reject", "edit"]
    notional: Decimal | None = None


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    logs.setup()   # one JSON line per record, with the run/order/network context
    app.state.pool = await init_db()
    await _kill_cancel_pass(app.state.pool)
    yield
    await app.state.pool.close()


async def _kill_cancel_pass(pool) -> None:
    """Startup poller: if the kill switch is engaged, run the cancellation pass.

    Paper cancels locally (that IS the paper venue). Testnet/mainnet are reported,
    not cancelled — a real venue cancel needs an explicit operator action
    (`make kill` with --apply), so a process restart can never move funds.
    """
    network = settings.network
    try:
        if not await kill.is_engaged(pool, network):
            return
        from app.exec.reconcile import cancel_open_orders

        report = await cancel_open_orders(pool, network, apply=network == "paper",
                                          actor="system", reason="kill_switch_at_startup")
        log.warning("kill switch engaged at startup on %s: %s", network, report)
    except Exception:  # noqa: BLE001 — startup must never die on a kill-switch poll
        log.exception("kill cancellation pass failed at startup")


app = FastAPI(title="perp-desk", lifespan=lifespan)
app.include_router(exec_api.router)
app.include_router(api_c5.router)
app.include_router(chat_api.router)


def _pool():
    return app.state.pool


def _as_of(as_of: datetime | None) -> datetime:
    return as_of or datetime.now(tz=UTC)


@app.get("/health")
async def health() -> dict:
    try:
        await _pool().fetchval("SELECT 1")
        db_up = True
    except Exception:  # noqa: BLE001 — health must never raise
        log.exception("db health check failed")
        db_up = False
    feed = {"db": db_up, "stale": [], "checked_at": None}
    if db_up:
        rows = await datahealth.refresh(_pool())
        feed["checked_at"] = datetime.now(tz=UTC).isoformat()
        feed["stale"] = [
            {"symbol": r["symbol"], "channel": r["channel"], "last_ts": r["last_ts"].isoformat()
             if r["last_ts"] else None, "gap_seconds": r["gap_seconds"]}
            for r in rows if r["stale"]
        ]
    return {"status": "ok" if db_up else "degraded", "feed": feed}


@app.get("/api/data-health")
async def data_health() -> list[dict]:
    rows = await datahealth.refresh(_pool())
    return [
        {"venue": r["venue"], "symbol": r["symbol"], "channel": r["channel"],
         "last_ts": r["last_ts"].isoformat() if r["last_ts"] else None,
         "gap_seconds": r["gap_seconds"], "stale": r["stale"],
         "checked_at": r["checked_at"].isoformat()}
        for r in rows
    ]


@app.get("/api/market/{symbol}")
async def market(symbol: str, as_of: datetime | None = None) -> dict:
    if symbol not in settings.symbols:
        raise HTTPException(404, f"unknown symbol {symbol}")
    at = _as_of(as_of)
    pool = _pool()
    return {
        "symbol": symbol,
        "as_of": at.isoformat(),
        "candles": await tools.candles(pool, symbol, as_of=at, limit=24),
        "funding": await tools.funding(pool, symbol, as_of=at, limit=24),
        "open_interest": await tools.open_interest(pool, symbol, as_of=at),
        "mark_prices": await tools.mark_prices(pool, symbol, as_of=at),
        "orderbook": (await tools.orderbook(pool, symbol, as_of=at) or [None])[0],
        "news": await tools.news(pool, as_of=at, symbols=[symbol], limit=5),
    }


# --- C3: risk surfaces. Every write below requires the operator password (the
# same dependency the network/unlock routes use): agent/chat tokens do not carry
# it, so no agent message can re-arm the kill switch or approve an order. With no
# OPERATOR_PASSWORD configured the surface fails closed (503). The kill CLI calls
# `app.risk.kill` directly, so it keeps working with the API down. ---


@app.post("/api/kill-switch")
async def kill_switch(body: KillSwitchBody,
                      actor: str = Depends(exec_api.require_operator)) -> dict:
    """Engage blocks new orders for the active network and, from the operator UI,
    CANCELS every open order too: paper/testnet directly, mainnet only inside a live
    operator unlock window (a cancel is a venue write). engage=false re-arms. The
    CLI keeps its explicit `--apply`; this route is already operator-gated, so the
    button and the CLI end up in the same place."""
    pool = _pool()
    network = settings.network
    if body.engage:
        cancel = network in ("paper", "testnet")
        if network == "mainnet":
            from app.risk.unlock import is_unlocked

            cancel = await is_unlocked(pool, network)
        report = await kill.engage(pool, network, actor=actor, reason=body.reason,
                                   flatten=body.flatten, cancel_apply=cancel)
        state = await kill.state(pool, network)
        if report is not None:
            state["cancel_pass"] = report
        return state
    await kill.re_arm(pool, network, actor=actor, reason=body.reason)
    return await kill.state(pool, network)


def _execution_payload(res) -> dict:
    return {
        "status": res.status,
        "order_id": str(res.order_id) if res.order_id else None,
        "state": res.state,
        "reason": res.reason,
        "filled_size": res.filled_size,
        "avg_price": res.avg_price,
        "latency_ms": res.latency_ms,
        "stop_order_id": str(res.stop_order_id) if res.stop_order_id else None,
    }


@app.post("/api/approvals/{intent_id}/decide")
async def decide_approval(intent_id: UUID, body: ApprovalDecideBody,
                          actor: str = Depends(exec_api.require_operator)) -> dict:
    """Operator decision on a pending ticket. An edit re-gates: config wins.
    With AUTO_EXECUTE_ON_APPROVE on, `approve` also runs the executor now (which
    still re-gates, claims the ticket and honours kill/network/mainnet locks)."""
    pool = _pool()
    try:
        out = await approvals.decide(pool, intent_id, action=body.action,
                                     notional=body.notional, actor=actor)
    except approvals.ApprovalError as e:
        raise HTTPException(409, str(e)) from e
    if body.action != "approve" or not settings.auto_execute_on_approve:
        return out
    from app.exec.runner import ExecRefused, execute_approved

    try:
        out["execution"] = _execution_payload(await execute_approved(pool, intent_id))
    except ExecRefused as e:
        out["execution"] = {"status": "refused", "reason": e.reason}
    except Exception as e:  # noqa: BLE001 — approval landed; report execution failure
        log.exception("auto-execute after approval failed for intent %s", intent_id)
        try:
            has_order = await pool.fetchval(
                "SELECT EXISTS (SELECT 1 FROM orders WHERE intent_id=$1)", intent_id)
            if not has_order:
                await approvals.release(pool, intent_id,
                                        reason=f"auto_execute_error: {type(e).__name__}")
        except Exception:  # noqa: BLE001 — never mask the approval result
            log.exception("could not release the claim after auto-execute error")
        out["execution"] = {"status": "error", "reason": f"{type(e).__name__}: {e}"}
    return out


@app.get("/api/audit")
async def audit_trail(limit: int = 50, offset: int = 0) -> dict:
    """Read-only, newest-first window over the append-only audit log."""
    limit = max(1, min(limit, 500))
    offset = max(0, offset)
    rows = await _pool().fetch(
        """SELECT id, ts, actor, actor_type, action, network, run_id, order_id, payload
           FROM audit_log ORDER BY id DESC LIMIT $1 OFFSET $2""", limit, offset)
    return {"limit": limit, "offset": offset, "rows": [
        {"id": r["id"], "ts": r["ts"].isoformat(), "actor": r["actor"],
         "actor_type": r["actor_type"], "action": r["action"], "network": r["network"],
         "run_id": str(r["run_id"]) if r["run_id"] else None,
         "order_id": str(r["order_id"]) if r["order_id"] else None,
         "payload": json.loads(r["payload"]) if r["payload"] else None}
        for r in rows]}
