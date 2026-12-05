"""Idempotent, resumable 30-day backfill for candles + funding.

CLI: python -m app.backfill --days 30 --symbols BTC,ETH,SOL

Anchoring + ON CONFLICT DO NOTHING make reruns safe:
- window end = start of the current hour, so a rerun covers the same closed window;
- every insert conflicts away duplicates;
- a channel's watermark row is written only after its window inserts cleanly,
  so a killed run resumes from what it finished and refetches the rest.

# ponytail: one REST call per channel covers <=5000 hourly candles (~208 days);
# chunk by startTime if anyone ever needs more.
"""
import argparse
import asyncio
import logging
from datetime import UTC, datetime, timedelta

from app.config import settings
from app.db import create_pool, init_db
from app.market import store
from app.market.rest import HyperliquidRest

log = logging.getLogger("backfill")

CHANNELS = ("candles", "funding")


def hour_floor(now: datetime) -> datetime:
    return now.replace(minute=0, second=0, microsecond=0)


def ts_ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


async def channel_done(pool, venue: str, symbol: str, channel: str,
                       from_ts: datetime, to_ts: datetime) -> bool:
    """Watermark says this exact window already completed."""
    sql = """SELECT completed_at IS NOT NULL AS done FROM backfill_state
             WHERE venue=$1 AND symbol=$2 AND channel=$3
               AND from_ts<=$4 AND to_ts>=$5"""
    async with pool.acquire() as conn:
        return bool(await conn.fetchval(sql, venue, symbol, channel, from_ts, to_ts))


async def mark_done(pool, venue: str, symbol: str, channel: str,
                    from_ts: datetime, to_ts: datetime) -> None:
    sql = """INSERT INTO backfill_state (venue, symbol, channel, from_ts, to_ts, completed_at)
             VALUES ($1,$2,$3,$4,$5,now())
             ON CONFLICT (venue, symbol, channel)
             DO UPDATE SET from_ts=EXCLUDED.from_ts, to_ts=EXCLUDED.to_ts,
                           completed_at=now()"""
    async with pool.acquire() as conn:
        await conn.execute(sql, venue, symbol, channel, from_ts, to_ts)


async def backfill_symbol(pool, hl: HyperliquidRest, venue: str, symbol: str,
                          days: int, now: datetime) -> dict[str, int]:
    """Fill candles + funding for one symbol inside the anchored window. Returns window counts."""
    to_ts = hour_floor(now)
    from_ts = to_ts - timedelta(days=days)
    counts: dict[str, int] = {}

    if await channel_done(pool, venue, symbol, "candles", from_ts, to_ts):
        log.info("%s candles: watermark covers window, skipping", symbol)
    else:
        raw = await hl.candles(symbol, "1h", ts_ms(from_ts))
        rows = [store.candle_row(venue, symbol, c) for c in raw
                if from_ts <= store.ms_to_ts(c["t"]) < to_ts]
        await store.insert_candles(pool, rows)
        await mark_done(pool, venue, symbol, "candles", from_ts, to_ts)
    counts["candles"] = await store.count_window(pool, "candles", venue, symbol, from_ts, to_ts)

    await asyncio.sleep(0.25)  # brief pause between REST calls

    if await channel_done(pool, venue, symbol, "funding", from_ts, to_ts):
        log.info("%s funding: watermark covers window, skipping", symbol)
    else:
        # venue caps fundingHistory at 500 records per call (~20.8 days): page in 20d sub-windows
        rows: list[tuple] = []
        cur = from_ts
        while cur < to_ts:
            chunk_end = min(cur + timedelta(days=20), to_ts)
            raw = await hl.funding_history(symbol, ts_ms(cur), ts_ms(chunk_end))
            rows += [store.funding_row(venue, symbol, f) for f in raw
                     if cur <= store.ms_to_ts(f["time"]) < chunk_end]
            cur = chunk_end
            await asyncio.sleep(0.25)
        await store.insert_funding(pool, rows)
        await mark_done(pool, venue, symbol, "funding", from_ts, to_ts)
    counts["funding"] = await store.count_window(pool, "funding_rates", venue, symbol, from_ts, to_ts)
    return counts


async def run_backfill(pool, hl: HyperliquidRest, symbols: list[str],
                       days: int, now: datetime | None = None) -> dict[str, dict[str, int]]:
    now = now or datetime.now(tz=UTC)
    result: dict[str, dict[str, int]] = {}
    for symbol in symbols:
        result[symbol] = await backfill_symbol(pool, hl, settings.venue, symbol, days, now)
        log.info("%s: %s", symbol, result[symbol])
        await asyncio.sleep(0.25)
    return result


async def main_async(days: int, symbols: list[str]) -> dict[str, dict[str, int]]:
    pool = await init_db()
    hl = HyperliquidRest(settings.hl_rest_url)
    try:
        return await run_backfill(pool, hl, symbols, days)
    finally:
        await hl.aclose()
        await pool.close()


def main() -> None:
    p = argparse.ArgumentParser(description="Idempotent market-data backfill")
    p.add_argument("--days", type=int, default=30)
    p.add_argument("--symbols", type=lambda s: s.split(","), default=settings.symbols)
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    result = asyncio.run(main_async(args.days, args.symbols))
    for symbol, counts in result.items():
        print(f"{symbol}: candles={counts['candles']} funding={counts['funding']}")


if __name__ == "__main__":
    main()
