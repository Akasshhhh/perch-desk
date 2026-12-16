"""C5 integration surfaces: app state, runs, the run SSE stream, desk, history.

Everything here is read-only except `POST /api/runs` (operator header). The
stream is a DB poller rather than an in-process bus: it survives an API restart,
works from any worker, and needs no change to the pipeline. Cost: agent output
arrives whole per stage (no token-level deltas) one poll later.

This module adds no state, no table and no behaviour of its own — it reads the
rows C2/C3/C4 already write.
"""
import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from app.agents import persist
from app.config import settings
from app.exec.api import require_operator
from app.risk import kill

log = logging.getLogger("api.c5")
router = APIRouter(prefix="/api")

TERMINAL = ("completed", "no_trade", "failed", "budget_exceeded")
POLL_S = 0.8


def _j(row) -> dict:
    """Record -> JSON-safe dict (Decimal -> str, datetime -> iso)."""
    return {k: (str(v) if isinstance(v, Decimal) else
                v.isoformat() if hasattr(v, "isoformat") else v)
            for k, v in dict(row).items()}


def _profile() -> str:
    try:
        from app.agents.providers import load_models_config

        return load_models_config().get("model_profile", "free")
    except Exception:  # noqa: BLE001 — state must render even with a broken config
        return "free"


def _load_json(v):
    return json.loads(v) if isinstance(v, str) else v


# --- state -------------------------------------------------------------------


@router.get("/state")
async def state(request: Request) -> dict:
    """Network, model profile, kill switch, mainnet lock. Never 500s."""
    pool = request.app.state.pool
    ks = await kill.state(pool, settings.network)
    unlocked_until = await pool.fetchval(
        "SELECT max(expires_at) FROM network_unlocks "
        "WHERE network='mainnet' AND expires_at > now()")
    return {
        "network": settings.network,
        "model_profile": _profile(),
        "kill_switch": ks,
        "mainnet": {
            "locked": unlocked_until is None,
            "unlocked_until": unlocked_until.isoformat() if unlocked_until else None,
        },
        "operator_surface": bool(settings.operator_password),
        "checked_at": datetime.now(tz=UTC).isoformat(),
    }


@router.get("/operator/verify")
async def operator_verify(request: Request) -> dict:
    """Cheap credential probe for the web login (no side effects)."""
    actor = require_operator(request)
    return {"ok": True, "actor": actor}


# --- runs --------------------------------------------------------------------

RUN_COLS = """id, as_of, symbol, network, model_profile, status, chop_score,
              tokens_in, tokens_out, cost_usd, started_at, finished_at, error"""

_tasks: set[asyncio.Task] = set()


class RunBody(BaseModel):
    symbol: Literal["BTC", "ETH", "SOL"] = "BTC"
    as_of: datetime | None = None
    model_profile: Literal["free", "paid"] | None = None


async def enqueue_run(pool, *, symbol: str, profile: str, as_of: datetime) -> dict:
    """Create the run row and start the pipeline in the background.

    Shared by `POST /api/runs` and the chat confirm card so a chat-confirmed run
    and an operator-launched run go through the exact same path.
    """
    run_id = uuid4()
    await persist.insert_run(pool, as_of=as_of, symbol=symbol,
                             network=settings.network, model_profile=profile,
                             run_id=run_id, status="queued")

    async def _bg() -> None:
        from app.agents.runner import run_one

        try:
            await run_one(pool, symbol, as_of, profile, run_id=run_id)
        except Exception:  # noqa: BLE001 — run_one records its own failure status
            log.exception("background run %s crashed", run_id)

    task = asyncio.create_task(_bg())
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return {"run_id": str(run_id), "status": "queued", "symbol": symbol,
            "model_profile": profile, "network": settings.network,
            "as_of": as_of.isoformat()}


@router.post("/runs", status_code=202)
async def start_run(request: Request, body: RunBody,
                    actor: str = Depends(require_operator)) -> dict:
    """Queue one pipeline run in the background. Returns at once with the id."""
    profile = body.model_profile or _profile()
    as_of = body.as_of or datetime.now(tz=UTC).replace(microsecond=0)
    # Point-in-time: a future as_of would make every freshness check read a
    # negative age. One minute of clock skew is tolerated, more is refused.
    if as_of > datetime.now(tz=UTC) + timedelta(seconds=60):
        raise HTTPException(422, "as_of is in the future; the desk never prices ahead")
    return await enqueue_run(request.app.state.pool, symbol=body.symbol,
                             profile=profile, as_of=as_of)


@router.get("/runs")
async def list_runs(request: Request, limit: int = 50, offset: int = 0) -> dict:
    limit, offset = max(1, min(limit, 500)), max(0, offset)
    rows = await request.app.state.pool.fetch(
        f"SELECT {RUN_COLS} FROM runs ORDER BY started_at DESC LIMIT $1 OFFSET $2",
        limit, offset)
    return {"limit": limit, "offset": offset, "runs": [_j(r) for r in rows]}


@router.get("/runs/{run_id}")
async def get_run(request: Request, run_id: UUID) -> dict:
    pool = request.app.state.pool
    run = await pool.fetchrow(f"SELECT {RUN_COLS} FROM runs WHERE id=$1", run_id)
    if run is None:
        raise HTTPException(404, f"unknown run {run_id}")
    outputs = await pool.fetch(
        """SELECT id, role, stage, model, content, tokens_in, tokens_out, cost_usd,
                  created_at FROM agent_outputs WHERE run_id=$1 ORDER BY id""", run_id)
    intent = None
    try:
        from app.risk.approvals import load_intent

        intent = load_intent_json(await load_intent(pool, run_id))
    except Exception:  # noqa: BLE001 — no intent artifact is a normal no-trade run
        pass
    verdict = await pool.fetchrow(
        "SELECT intent_id, run_id, network, mode, verdict, checks, reasons, mark_price, "
        "data_ts, created_at FROM gate_verdicts WHERE run_id=$1 "
        "ORDER BY created_at DESC LIMIT 1", run_id)
    approval = await pool.fetchrow(
        "SELECT intent_id, run_id, status, edited_notional, decided_by, decided_at "
        "FROM approvals WHERE run_id=$1 ORDER BY intent_id LIMIT 1", run_id)
    return {"run": _j(run), "agent_outputs": [_output(r) for r in outputs],
            "intent": intent, "verdict": _verdict(verdict),
            "approval": _j(approval) if approval else None,
            "approvals": [_j(r) for r in await pool.fetch(
                "SELECT intent_id, run_id, status, edited_notional, decided_by, "
                "decided_at FROM approvals WHERE run_id=$1", run_id)]}


def load_intent_json(intent) -> dict:
    d = intent.model_dump(mode="json") if hasattr(intent, "model_dump") else dict(intent)
    return {k: (str(v) if isinstance(v, Decimal) else v) for k, v in d.items()}


def _output(r) -> dict:
    d = _j(r)
    d["content"] = _load_json(d["content"])
    return d


def _verdict(r) -> dict | None:
    if r is None:
        return None
    d = _j(r)
    d["checks"] = _load_json(d["checks"]) or []
    d["reasons"] = list(d["reasons"] or [])
    return d


@router.get("/runs/{run_id}/stream")
async def stream_run(request: Request, run_id: UUID) -> StreamingResponse:
    """SSE: stage/agent_delta/agent_done/intent/verdict/done/error.

    Events are derived from persisted rows, so a late subscriber gets the full
    replay and a finished run closes immediately.
    """

    async def gen():
        pool = request.app.state.pool
        seen_outputs: set[int] = set()
        sent_intent = sent_verdict = False
        last_ping = 0.0
        loop = asyncio.get_running_loop()
        while True:
            run = await pool.fetchrow(
                "SELECT id, status, error, finished_at FROM runs WHERE id=$1", run_id)
            if run is None:
                yield _sse("error", {"error": f"unknown run {run_id}"})
                return
            rows = await pool.fetch(
                """SELECT id, role, stage, model, content, tokens_in, tokens_out,
                          cost_usd, created_at FROM agent_outputs
                    WHERE run_id=$1 ORDER BY id""", run_id)
            for r in rows:
                if r["id"] in seen_outputs:
                    continue
                seen_outputs.add(r["id"])
                out = _output(r)
                yield _sse("stage", {"role": out["role"], "stage": out["stage"],
                                     "model": out["model"]})
                yield _sse("agent_delta", {"role": out["role"], "stage": out["stage"],
                                           "delta": out["content"]})
                yield _sse("agent_done", out)
            if not sent_intent:
                intent = await pool.fetchrow(
                    "SELECT content FROM agent_outputs WHERE run_id=$1 AND "
                    "stage IN ('intent','intent_edited','intent_resized') "
                    "ORDER BY id DESC LIMIT 1", run_id)
                if intent is not None:
                    c = _load_json(intent["content"])
                    if "notional_usd" in c:
                        sent_intent = True
                        yield _sse("intent", c)
            if not sent_verdict:
                v = await pool.fetchrow(
                    "SELECT intent_id, run_id, network, mode, verdict, checks, reasons, "
                    "mark_price, data_ts, created_at FROM gate_verdicts "
                    "WHERE run_id=$1 ORDER BY created_at DESC LIMIT 1", run_id)
                if v is not None:
                    sent_verdict = True
                    yield _sse("verdict", _verdict(v))
            if run["status"] in TERMINAL:
                yield _sse("done", {"run_id": str(run_id), "status": run["status"],
                                    "error": run["error"],
                                    "finished_at": run["finished_at"].isoformat()
                                    if run["finished_at"] else None})
                return
            now = loop.time()
            if now - last_ping > 15:
                last_ping = now
                yield ": ping\n\n"
            await asyncio.sleep(POLL_S)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no",
                                      "Connection": "keep-alive"})


def _sse(event: str, data) -> str:
    return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"


# --- desk --------------------------------------------------------------------

OPEN_STATES = ("intent", "checked", "submitted", "acknowledged", "partially_filled")


@router.get("/desk")
async def desk(request: Request) -> dict:
    pool = request.app.state.pool
    network = settings.network
    positions = await pool.fetch(
        """SELECT network, symbol, size, entry_price, mark_price, liquidation_price,
                  unrealized_pnl, funding_paid, updated_at
             FROM positions WHERE network=$1 AND size <> 0 ORDER BY symbol""", network)
    orders = await pool.fetch(
        """SELECT id, run_id, symbol, side, order_type, size, price, stop_price,
                  reduce_only, state, order_role, cloid, venue_oid, filled_size,
                  avg_fill_price, created_at
             FROM orders WHERE network=$1 AND state = ANY($2::text[])
             ORDER BY created_at DESC LIMIT 50""", network, list(OPEN_STATES))
    fills = await pool.fetch(
        """SELECT f.order_id, o.symbol, f.venue_fill_id, f.price, f.size, f.fee_usd,
                  f.ts FROM fills f LEFT JOIN orders o ON o.id = f.order_id
            WHERE f.network=$1 ORDER BY f.ts DESC LIMIT 50""", network)
    equity = await _equity(network)
    last = max([r["updated_at"] for r in positions]
               + [r["created_at"] for r in orders] + [r["ts"] for r in fills],
               default=None)
    return {"network": network, "equity": equity,
            "positions": [_j(r) for r in positions], "orders": [_j(r) for r in orders],
            "fills": [_j(r) for r in fills],
            "updated_at": datetime.now(tz=UTC).isoformat(),
            "stale_seconds": None if last is None else int(
                (datetime.now(tz=UTC) - last).total_seconds())}


async def _equity(network: str) -> dict:
    if network == "paper":
        return {"value": None, "source": "paper",
                "note": "paper venue: equity is simulated, no account value"}
    try:
        from app.exec.venue import build_venue

        venue = build_venue(network, read_only=True)
        acct = await venue.account()
        await venue.aclose()
        summary = acct.get("margin_summary") or acct.get("marginSummary") or {}
        value = (summary.get("accountValue") or summary.get("account_value")
                 or acct.get("accountValue") or acct.get("account_value")
                 or acct.get("withdrawable"))
        return {"value": str(value) if value is not None else None,
                "source": "venue", "note": None}
    except Exception as e:  # noqa: BLE001 — a venue hiccup must not 500 the desk
        return {"value": None, "source": "venue",
                "note": f"venue read failed: {type(e).__name__}: {e}"}


@router.get("/approvals")
async def approvals_pending(request: Request, status: str = "pending",
                            limit: int = 50) -> dict:
    rows = await request.app.state.pool.fetch(
        """SELECT a.intent_id, a.run_id, a.status, a.edited_notional, a.decided_by,
                  a.decided_at, r.symbol, r.network
             FROM approvals a LEFT JOIN runs r ON r.id = a.run_id
            WHERE a.status=$1 ORDER BY a.intent_id DESC LIMIT $2""",
        status, max(1, min(limit, 200)))
    return {"status": status, "approvals": [_j(r) for r in rows]}


# --- history -----------------------------------------------------------------

LATENCY_EDGES = [0, 10, 25, 50, 100, 250, 500, 1000]


@router.get("/history")
async def history(request: Request, limit: int = 50) -> dict:
    limit = max(1, min(limit, 200))
    pool = request.app.state.pool
    network = settings.network
    runs = await pool.fetch(
        f"SELECT {RUN_COLS} FROM runs ORDER BY started_at DESC LIMIT $1", limit)
    decisions = await pool.fetch(
        """SELECT id, run_id, approved, action, final_notional, horizon_h, pnl_usd,
                  fees_usd, funding_usd, scored_at FROM decisions
            ORDER BY id DESC LIMIT $1""", limit)
    orders = await pool.fetch(
        """SELECT id, run_id, symbol, side, state, size, price, order_role, latency_ms,
                  created_at FROM orders WHERE network=$1 ORDER BY created_at DESC
           LIMIT $2""", network, limit)
    audit = await pool.fetch(
        """SELECT id, ts, actor, actor_type, action, network, run_id, order_id, payload
             FROM audit_log ORDER BY id DESC LIMIT $1""", limit)
    cost = await pool.fetchrow(
        """SELECT count(*) AS runs, coalesce(sum(cost_usd),0) AS total,
                  coalesce(avg(cost_usd),0) AS avg FROM runs""")
    per_run = await pool.fetch(
        """SELECT id AS run_id, symbol, cost_usd, status, started_at FROM runs
            ORDER BY started_at DESC LIMIT $1""", limit)
    lat = await pool.fetch(
        "SELECT latency_ms FROM latency_samples WHERE network=$1 ORDER BY id DESC "
        "LIMIT 10000", network)
    vals = sorted(r["latency_ms"] for r in lat)

    def pct(p: float):
        if not vals:
            return None
        return vals[min(len(vals) - 1, max(0, round(p * (len(vals) - 1))))]

    buckets = []
    for i, edge in enumerate(LATENCY_EDGES):
        nxt = LATENCY_EDGES[i + 1] if i + 1 < len(LATENCY_EDGES) else None
        count = sum(1 for v in vals if v >= edge and (nxt is None or v < nxt))
        buckets.append({"label": f"{edge}-{nxt}ms" if nxt else f"{edge}ms+",
                        "count": count})
    return {
        "network": network,
        "runs": [_j(r) for r in runs],
        "decisions": [_j(r) for r in decisions],
        "orders": [_j(r) for r in orders],
        "audit": [_j(r) for r in audit],
        "cost": {"runs": cost["runs"], "total_usd": str(cost["total"]),
                 "avg_usd": str(cost["avg"]),
                  "per_run": [_j(r) for r in per_run]},
        "latency": {"samples": len(vals), "p50_ms": pct(0.50), "p95_ms": pct(0.95),
                    "buckets": buckets, "checked_at": datetime.now(tz=UTC).isoformat()},
    }


__all__ = ["router"]
