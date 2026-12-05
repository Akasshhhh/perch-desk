"""FastAPI surface for C1: health, data health, point-in-time market reads.

`as_of` is optional on the HTTP boundary (browsers read "latest"); when omitted the
server passes an explicit `now` into the tools — the tools themselves never
default, so no path can leak future rows.
"""
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from fastapi import FastAPI, HTTPException

from app import datahealth, tools
from app.config import settings
from app.db import init_db

log = logging.getLogger("api")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    app.state.pool = await init_db()
    yield
    await app.state.pool.close()


app = FastAPI(title="perp-desk", lifespan=lifespan)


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
