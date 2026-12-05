"""Gap + stale detection per (venue, symbol, channel) -> data_health.

Gap: hourly channels (candles, funding) report the largest inter-row spacing beyond
the expected 3600s; snapshot channels (mark/oi/book) have no expected cadence, so
gap stays 0 and only staleness applies. Stale: last row older than the channel's
freshness budget at check time.

Run: python -m app.datahealth
"""
import asyncio
import logging
from datetime import UTC, datetime

import asyncpg

from app.config import settings
from app.db import init_db

log = logging.getLogger("datahealth")

HOURLY = {"candles": "candles", "funding": "funding_rates"}
SNAPSHOT = {"mark": "mark_prices", "oi": "open_interest", "book": "orderbook_snapshots"}
STALE_AFTER_S = {"candles": 2 * 3600, "funding": 2 * 3600, "mark": 900, "oi": 900, "book": 900}


async def _hourly_gap(conn: asyncpg.Connection, table: str, venue: str, symbol: str) -> tuple:
    extra = "AND interval='1h'" if table == "candles" else ""
    sql = f"""SELECT max(ts) AS last_ts,
                     COALESCE(max(extract(epoch FROM ts - lag) - 3600), 0) AS gap
              FROM (SELECT ts, lag(ts) OVER (ORDER BY ts) AS lag
                    FROM {table} WHERE venue=$1 AND symbol=$2 {extra}) x"""
    return await conn.fetchrow(sql, venue, symbol)


async def _snapshot_last(conn: asyncpg.Connection, table: str, venue: str, symbol: str):
    return await conn.fetchval(
        f"SELECT max(ts) FROM {table} WHERE venue=$1 AND symbol=$2", venue, symbol
    )


async def refresh(pool: asyncpg.Pool, symbols: list[str] | None = None,
                  now: datetime | None = None) -> list[asyncpg.Record]:
    """Recompute data_health for every symbol x channel; returns the refreshed rows."""
    now = now or datetime.now(tz=UTC)
    symbols = symbols or settings.symbols
    rows = []
    async with pool.acquire() as conn:
        for symbol in symbols:
            for channel in (*HOURLY, *SNAPSHOT):
                if channel in HOURLY:
                    r = await _hourly_gap(conn, HOURLY[channel], settings.venue, symbol)
                    last_ts, gap = r["last_ts"], max(0, int(r["gap"]))
                else:
                    last_ts = await _snapshot_last(conn, SNAPSHOT[channel], settings.venue, symbol)
                    gap = 0
                stale = last_ts is None or (now - last_ts).total_seconds() > STALE_AFTER_S[channel]
                await conn.execute(
                    """INSERT INTO data_health
                       (venue, symbol, channel, last_ts, gap_seconds, stale, checked_at)
                       VALUES ($1,$2,$3,$4,$5,$6,$7)
                       ON CONFLICT (venue, symbol, channel)
                       DO UPDATE SET last_ts=EXCLUDED.last_ts, gap_seconds=EXCLUDED.gap_seconds,
                                     stale=EXCLUDED.stale, checked_at=EXCLUDED.checked_at""",
                    settings.venue, symbol, channel, last_ts, gap, stale, now,
                )
                rows.append(await conn.fetchrow(
                    "SELECT * FROM data_health WHERE venue=$1 AND symbol=$2 AND channel=$3",
                    settings.venue, symbol, channel))
    return rows


async def main_async() -> None:
    pool = await init_db()
    try:
        rows = await refresh(pool)
        for r in rows:
            print(f"{r['symbol']:4} {r['channel']:8} last={r['last_ts']} "
                  f"gap_s={r['gap_seconds']} stale={r['stale']}")
    finally:
        await pool.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main_async())
