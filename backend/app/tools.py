"""Point-in-time read tools.

EVERY function takes `as_of` (keyword-only, required — nothing defaults to now)
and filters `ts <= as_of`; news filters `published_at <= as_of`. No row stamped
after `as_of` can ever be returned. Money/size serialize as strings, per CONTRACTS.
"""
import json
from datetime import datetime, timedelta

import asyncpg

from app.config import settings

_INTERVAL_SECONDS = {"m": 60, "h": 3600, "d": 86400}


def _interval_seconds(interval: str) -> int:
    """`15m` / `1h` / `1d` -> seconds. A source of truth, not a guess: the candle
    bucket length decides whether the bucket has closed by `as_of`."""
    return int(interval[:-1] or 1) * _INTERVAL_SECONDS[interval[-1]]


def _dec(v: object) -> str | None:
    return str(v) if v is not None else None


async def candles(pool: asyncpg.Pool, symbol: str, *, as_of: datetime,
                  interval: str = "1h", limit: int = 720) -> list[dict]:
    """Closed buckets only: a candle whose interval has not ended by `as_of` is
    still being mutated by the live feed, so it is not a point-in-time row.
    `ts + interval <= as_of` (computed as a cutoff) is the filter."""
    cutoff = as_of - timedelta(seconds=_interval_seconds(interval))
    rows = await pool.fetch(
        """SELECT symbol, interval, ts, open, high, low, close, volume FROM candles
           WHERE venue=$1 AND symbol=$2 AND interval=$3 AND ts<=$4
           ORDER BY ts DESC LIMIT $5""",
        settings.venue, symbol, interval, cutoff, limit)
    return [
        {"symbol": r["symbol"], "interval": r["interval"], "ts": r["ts"].isoformat(),
         "open": _dec(r["open"]), "high": _dec(r["high"]), "low": _dec(r["low"]),
         "close": _dec(r["close"]), "volume": _dec(r["volume"])}
        for r in reversed(rows)
    ]


async def funding(pool: asyncpg.Pool, symbol: str, *, as_of: datetime,
                  limit: int = 720) -> list[dict]:
    rows = await pool.fetch(
        """SELECT ts, rate, mark_price FROM funding_rates
           WHERE venue=$1 AND symbol=$2 AND ts<=$3 ORDER BY ts DESC LIMIT $4""",
        settings.venue, symbol, as_of, limit)
    return [
        {"ts": r["ts"].isoformat(), "rate": _dec(r["rate"]), "mark_price": _dec(r["mark_price"])}
        for r in reversed(rows)
    ]


async def open_interest(pool: asyncpg.Pool, symbol: str, *, as_of: datetime,
                        limit: int = 24) -> list[dict]:
    rows = await pool.fetch(
        """SELECT ts, oi FROM open_interest
           WHERE venue=$1 AND symbol=$2 AND ts<=$3 ORDER BY ts DESC LIMIT $4""",
        settings.venue, symbol, as_of, limit)
    return [{"ts": r["ts"].isoformat(), "oi": _dec(r["oi"])} for r in reversed(rows)]


async def mark_prices(pool: asyncpg.Pool, symbol: str, *, as_of: datetime,
                      limit: int = 24) -> list[dict]:
    rows = await pool.fetch(
        """SELECT ts, mark_price, oracle_price FROM mark_prices
           WHERE venue=$1 AND symbol=$2 AND ts<=$3 ORDER BY ts DESC LIMIT $4""",
        settings.venue, symbol, as_of, limit)
    return [
        {"ts": r["ts"].isoformat(), "mark_price": _dec(r["mark_price"]),
         "oracle_price": _dec(r["oracle_price"])}
        for r in reversed(rows)
    ]


async def latest_mark(pool: asyncpg.Pool, symbol: str, *, as_of: datetime,
                      network: str = "paper") -> dict | None:
    """The newest mark for the NETWORK an order targets, at or before as_of.

    testnet reads `network_marks` (that network's own snapshot); paper/mainnet read
    the public mainnet `mark_prices` (paper fills against live marks). No fallback
    across networks: a missing testnet mark is None, and the gate's freshness check
    is what rejects it.
    """
    if network == "testnet":
        row = await pool.fetchrow(
            """SELECT ts, mark_price, oracle_price FROM network_marks
               WHERE network=$1 AND venue=$2 AND symbol=$3 AND ts<=$4
               ORDER BY ts DESC LIMIT 1""", network, settings.venue, symbol, as_of)
    else:
        row = await pool.fetchrow(
            """SELECT ts, mark_price, oracle_price FROM mark_prices
               WHERE venue=$1 AND symbol=$2 AND ts<=$3 ORDER BY ts DESC LIMIT 1""",
            settings.venue, symbol, as_of)
    if row is None:
        return None
    return {"ts": row["ts"].isoformat(), "mark_price": _dec(row["mark_price"]),
            "oracle_price": _dec(row["oracle_price"])}


async def orderbook(pool: asyncpg.Pool, symbol: str, *, as_of: datetime,
                    limit: int = 1) -> list[dict]:
    rows = await pool.fetch(
        """SELECT ts, bids, asks FROM orderbook_snapshots
           WHERE venue=$1 AND symbol=$2 AND ts<=$3 ORDER BY ts DESC LIMIT $4""",
        settings.venue, symbol, as_of, limit)
    return [
        {"ts": r["ts"].isoformat(), "bids": json.loads(r["bids"]), "asks": json.loads(r["asks"])}
        for r in reversed(rows)
    ]


async def news(pool: asyncpg.Pool, *, as_of: datetime, symbols: list[str] | None = None,
               limit: int = 50) -> list[dict]:
    """Newest-first news with published_at <= as_of; optional symbol filter."""
    if symbols:
        rows = await pool.fetch(
            """SELECT id, source, published_at, headline, body, url, symbols FROM news_items
               WHERE published_at<=$1 AND symbols && $2::text[]
               ORDER BY published_at DESC LIMIT $3""",
            as_of, symbols, limit)
    else:
        rows = await pool.fetch(
            """SELECT id, source, published_at, headline, body, url, symbols FROM news_items
               WHERE published_at<=$1 ORDER BY published_at DESC LIMIT $2""",
            as_of, limit)
    return [
        {"id": str(r["id"]), "source": r["source"], "published_at": r["published_at"].isoformat(),
         "headline": r["headline"], "body": r["body"], "url": r["url"], "symbols": r["symbols"]}
        for r in rows
    ]
