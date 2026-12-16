"""Operator-only execution surfaces.

Every write here requires the OPERATOR_PASSWORD header. Agent/chat/tool paths do
not have that header and cannot reach these routes: no agent message can switch
the network or unlock mainnet (risk-gate-invariants).

* POST /api/network          — switch the active network (mainnet needs a live unlock)
* POST /api/mainnet/unlock   — operator unlock window with a TTL
* GET  /api/orders           — orders for the active network
* GET  /api/positions        — positions for the active network
"""
import secrets
import time
from datetime import UTC, datetime
from decimal import Decimal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from app.config import settings
from app.exec.venue import VenueError, load_credentials
from app.risk import unlock as unlock_mod
from app.risk.audit import audit

router = APIRouter(prefix="/api")

MAINNET = "mainnet"

# Operator auth is a shared password on a write surface: throttle the guesses. In
# memory only (no dependency, no table) — the API runs one worker (settings.network
# is process-global too, see STATE watch #21).
AUTH_LIMIT = 10
AUTH_WINDOW_S = 60.0
_attempts: dict[str, list[float]] = {}


def _rate_limited(key: str) -> bool:
    """True when `key` already spent its attempts inside the window.

    # ponytail: one dict, never pruned by size — fine for a single-tenant desk; add
    # eviction if this ever faces the open internet.
    """
    now = time.monotonic()
    hits = [t for t in _attempts.get(key, []) if now - t < AUTH_WINDOW_S]
    if len(hits) >= AUTH_LIMIT:
        _attempts[key] = hits
        return True
    hits.append(now)
    _attempts[key] = hits
    return False


class NetworkBody(BaseModel):
    network: str = Field(pattern="^(paper|testnet|mainnet)$")


class UnlockBody(BaseModel):
    confirm: str


def _pool(request: Request):
    return request.app.state.pool


def require_operator(request: Request) -> str:
    """Constant-time password check. No password configured = surface disabled."""
    expected = settings.operator_password
    if not expected:
        raise HTTPException(503, "OPERATOR_PASSWORD is not configured; operator surface disabled")
    if _rate_limited(request.client.host if request.client else "unknown"):
        raise HTTPException(429, "too many operator auth attempts; retry in a minute")
    given = request.headers.get("x-operator-password", "")
    # str vs str raises `TypeError: comparing strings with non-ASCII characters is
    # not supported` — one non-ASCII header byte was a 500 on the auth path. Bytes.
    if not secrets.compare_digest(given.encode(), expected.encode()):
        raise HTTPException(401, "operator password required")
    return "operator"


@router.post("/network")
async def switch_network(request: Request, body: NetworkBody) -> dict:
    actor = require_operator(request)
    pool = _pool(request)
    target = body.network
    previous = settings.network

    if target == MAINNET:
        if not await unlock_mod.is_unlocked(pool, MAINNET):
            raise HTTPException(423, "mainnet is locked: POST /api/mainnet/unlock first")
    if target != "paper":
        try:
            load_credentials(target)
        except VenueError as e:
            raise HTTPException(400, f"{target} venue is not configured: {e}") from e

    settings.network = target
    async with pool.acquire() as conn:
        await audit(conn, actor=actor, actor_type="operator", action="network_switch",
                    network=target, payload={"from": previous, "to": target})
    return {"network": target, "previous": previous}


@router.post("/mainnet/unlock")
async def mainnet_unlock(request: Request, body: UnlockBody) -> dict:
    actor = require_operator(request)
    try:
        return await unlock_mod.unlock(_pool(request), MAINNET, actor=actor,
                                       confirm=body.confirm)
    except unlock_mod.UnlockError as e:
        raise HTTPException(400, str(e)) from e


@router.post("/mainnet/lock")
async def mainnet_lock(request: Request) -> dict:
    """Close every open unlock window now (the static yaml lock was never lifted)."""
    actor = require_operator(request)
    pool = _pool(request)
    async with pool.acquire() as conn:
        async with conn.transaction():
            n = await conn.fetchval(
                "WITH closed AS (UPDATE network_unlocks SET expires_at = now() "
                "WHERE network=$1 AND expires_at > now() RETURNING 1) "
                "SELECT count(*) FROM closed", MAINNET)
            await audit(conn, actor=actor, actor_type="operator", action="lock",
                        network=MAINNET, payload={"windows_closed": n})
    if settings.network == MAINNET:
        settings.network = "paper"
    return {"network": settings.network, "windows_closed": n}


def _jsonable(row) -> dict:
    return {k: (str(v) if isinstance(v, Decimal) else v.isoformat()
                if hasattr(v, "isoformat") else v)
            for k, v in dict(row).items()}


@router.get("/orders")
async def list_orders(request: Request, state: str | None = None,
                      limit: int = 50) -> dict:
    limit = max(1, min(limit, 500))
    sql = """SELECT id, run_id, intent_id, network, symbol, side, order_type, tif, size,
                    price, stop_price, reduce_only, cloid, venue_oid, state, reject_reason,
                    latency_ms, order_role, parent_order_id, filled_size, avg_fill_price,
                    attempt, gate_verdict_id, mark_ts, created_at, updated_at
               FROM orders WHERE network=$1"""
    args: list = [settings.network]
    if state:
        sql += f" AND state=${len(args) + 1}"
        args.append(state)
    sql += f" ORDER BY created_at DESC LIMIT ${len(args) + 1}"
    args.append(limit)
    rows = await _pool(request).fetch(sql, *args)
    return {"network": settings.network, "orders": [_jsonable(r) for r in rows]}


@router.get("/positions")
async def list_positions(request: Request) -> dict:
    rows = await _pool(request).fetch(
        """SELECT network, symbol, size, entry_price, mark_price, liquidation_price,
                  unrealized_pnl, funding_paid, updated_at
             FROM positions WHERE network=$1 AND size <> 0 ORDER BY symbol""", settings.network)
    return {"network": settings.network, "positions": [_jsonable(r) for r in rows]}


@router.get("/exec/latency")
async def latency_percentiles(request: Request, limit: int = 1000) -> dict:
    """p50/p95 for both numbers, over the last `limit` samples.

    `p50_ms`/`p95_ms` are the spec metric (gate market-data ts -> venue ack);
    `venue_rtt_p50_ms`/`venue_rtt_p95_ms` are the pure venue round trip
    (submit start -> venue ack), null for rows written before that was measured.
    """
    rows = await _pool(request).fetch(
        """SELECT latency_ms, venue_rtt_ms FROM latency_samples WHERE network=$1
            ORDER BY id DESC LIMIT $2""", settings.network, max(1, min(limit, 10000)))
    vals = sorted(r["latency_ms"] for r in rows)
    rtt = sorted(r["venue_rtt_ms"] for r in rows if r["venue_rtt_ms"] is not None)
    if not vals:
        return {"network": settings.network, "samples": 0, "p50_ms": None, "p95_ms": None,
                "venue_rtt_samples": 0, "venue_rtt_p50_ms": None,
                "venue_rtt_p95_ms": None}

    def pct(series: list[int], p: float) -> int | None:
        if not series:
            return None
        idx = min(len(series) - 1, max(0, int(round(p * (len(series) - 1)))))
        return series[idx]

    return {"network": settings.network, "samples": len(vals), "p50_ms": pct(vals, 0.50),
            "p95_ms": pct(vals, 0.95), "max_ms": vals[-1],
            "venue_rtt_samples": len(rtt), "venue_rtt_p50_ms": pct(rtt, 0.50),
            "venue_rtt_p95_ms": pct(rtt, 0.95),
            "venue_rtt_max_ms": rtt[-1] if rtt else None,
            "checked_at": datetime.now(tz=UTC).isoformat()}


__all__ = ["require_operator", "router"]
