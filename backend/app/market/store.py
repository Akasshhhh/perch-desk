"""Row mapping + idempotent inserts for market tables. All money/size values stay strings
through asyncpg into `numeric` columns — never float."""
import json
from datetime import UTC, datetime

import asyncpg


def ms_to_ts(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=UTC)


# --- mappers: raw venue payload -> row tuple ---

def candle_row(venue: str, symbol: str, c: dict) -> tuple:
    return (venue, symbol, c["i"], ms_to_ts(c["t"]), c["o"], c["h"], c["l"], c["c"], c["v"])


def funding_row(venue: str, symbol: str, f: dict, mark_price: str | None = None) -> tuple:
    return (venue, symbol, ms_to_ts(f["time"]), f["fundingRate"], mark_price)


def ctx_rows(venue: str, symbol: str, ctx: dict, ts: datetime) -> dict[str, tuple]:
    """One asset-context event -> mark, OI and funding rows sharing the event timestamp."""
    return {
        "mark": (venue, symbol, ts, ctx["markPx"], ctx.get("oraclePx")),
        "oi": (venue, symbol, ts, ctx["openInterest"]),
        "funding": (venue, symbol, ts, ctx["funding"], ctx.get("markPx")),
    }


def book_row(venue: str, symbol: str, b: dict) -> tuple:
    bids, asks = b["levels"][0], b["levels"][1]
    return (venue, symbol, ms_to_ts(b["time"]), json.dumps(bids), json.dumps(asks))


# --- idempotent inserts (unique keys from CONTRACTS) ---

async def insert_candles(pool: asyncpg.Pool, rows: list[tuple], upsert: bool = False) -> None:
    if not rows:
        return
    conflict = (
        "(venue, symbol, interval, ts) "
        "DO UPDATE SET open=EXCLUDED.open, high=EXCLUDED.high, low=EXCLUDED.low,"
        " close=EXCLUDED.close, volume=EXCLUDED.volume"
        if upsert
        else "DO NOTHING"
    )
    sql = f"""INSERT INTO candles (venue, symbol, interval, ts, open, high, low, close, volume)
              VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9) ON CONFLICT {conflict}"""
    async with pool.acquire() as conn:
        await conn.executemany(sql, rows)


async def _insert_many(pool: asyncpg.Pool, table: str, cols: list[str], rows: list[tuple]) -> None:
    if not rows:
        return
    ph = ",".join(f"${i + 1}" for i in range(len(cols)))
    sql = f"INSERT INTO {table} ({','.join(cols)}) VALUES ({ph}) ON CONFLICT DO NOTHING"
    async with pool.acquire() as conn:
        await conn.executemany(sql, rows)


async def insert_funding(pool: asyncpg.Pool, rows: list[tuple]) -> None:
    await _insert_many(pool, "funding_rates", ["venue", "symbol", "ts", "rate", "mark_price"], rows)


async def insert_oi(pool: asyncpg.Pool, rows: list[tuple]) -> None:
    await _insert_many(pool, "open_interest", ["venue", "symbol", "ts", "oi"], rows)


async def insert_marks(pool: asyncpg.Pool, rows: list[tuple]) -> None:
    await _insert_many(
        pool, "mark_prices", ["venue", "symbol", "ts", "mark_price", "oracle_price"], rows)


async def upsert_network_marks(pool: asyncpg.Pool, rows: list[tuple]) -> None:
    """Latest row per (network, symbol): a snapshot REPLACES the previous one.

    rows: (network, venue, symbol, ts, mark_price, oracle_price). Not a history
    table — the gate reads the newest target-network mark at or before as_of, and an
    old testnet mark must not linger as a "fresh" candidate behind a new one.
    """
    if not rows:
        return
    sql = """INSERT INTO network_marks
             (network, venue, symbol, ts, mark_price, oracle_price)
             VALUES ($1,$2,$3,$4,$5,$6)
             ON CONFLICT (network, symbol) DO UPDATE SET venue=EXCLUDED.venue,
               ts=EXCLUDED.ts, mark_price=EXCLUDED.mark_price,
               oracle_price=EXCLUDED.oracle_price, ingested_at=now()
             WHERE EXCLUDED.ts >= network_marks.ts"""
    async with pool.acquire() as conn:
        await conn.executemany(sql, rows)


async def insert_books(pool: asyncpg.Pool, rows: list[tuple]) -> None:
    if not rows:
        return
    sql = """INSERT INTO orderbook_snapshots (venue, symbol, ts, bids, asks)
             VALUES ($1,$2,$3,$4::jsonb,$5::jsonb) ON CONFLICT DO NOTHING"""
    async with pool.acquire() as conn:
        await conn.executemany(sql, rows)


async def insert_news(pool: asyncpg.Pool, rows: list[tuple]) -> None:
    """rows: (source, external_id, published_at, headline, body, url, symbols, raw_json_str)"""
    if not rows:
        return
    sql = """INSERT INTO news_items
             (source, external_id, published_at, headline, body, url, symbols, raw)
             VALUES ($1,$2,$3,$4,$5,$6,$7,$8::jsonb) ON CONFLICT DO NOTHING"""
    async with pool.acquire() as conn:
        await conn.executemany(sql, rows)


async def count_window(pool: asyncpg.Pool, table: str, venue: str, symbol: str,
                       from_ts: datetime, to_ts: datetime) -> int:
    """Row count for a symbol's channel inside [from_ts, to_ts) — backfill reporting/tests."""
    sql = (f"SELECT count(*) FROM {table} "
           f"WHERE venue=$1 AND symbol=$4 AND ts>=$2 AND ts<$3")
    async with pool.acquire() as conn:
        return await conn.fetchval(sql, venue, from_ts, to_ts, symbol)
