"""Gap + stale detection: a missing hourly candle shows up as gap_seconds, an old
last_ts marks the channel stale, and data_health rows upsert per unique key."""
from datetime import UTC, datetime, timedelta

from app import datahealth
from app.config import settings
from app.market import store

BASE = datetime(2026, 12, 1, tzinfo=UTC)


def _candles(ts_list: list[datetime]) -> list[tuple]:
    return [(settings.venue, "BTC", "1h", ts, "1", "2", "0.5", "1.5", "10") for ts in ts_list]


async def _health_row(pool, channel: str):
    async with pool.acquire() as conn:
        return await conn.fetchrow(
            "SELECT * FROM data_health WHERE venue=$1 AND symbol='BTC' AND channel=$2",
            settings.venue, channel)


async def test_gap_detection_reports_missing_hour(pool):
    # hours 0..3 but hour 2 is missing -> one gap of 2h -> gap_seconds == 3600
    await store.insert_candles(pool, _candles([BASE, BASE + timedelta(hours=1),
                                               BASE + timedelta(hours=3)]))
    await datahealth.refresh(pool, symbols=["BTC"])

    row = await _health_row(pool, "candles")
    assert row["gap_seconds"] == 3600, "a 2h spacing is exactly one missing hour"
    assert row["last_ts"] == BASE + timedelta(hours=3)


async def test_perfect_series_has_no_gap(pool):
    await store.insert_candles(pool, _candles([BASE + timedelta(hours=i) for i in range(5)]))
    await datahealth.refresh(pool, symbols=["BTC"])
    assert (await _health_row(pool, "candles"))["gap_seconds"] == 0


async def test_stale_detection(pool):
    now = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
    # candles budget is 2h; last candle 3h old -> stale
    await store.insert_candles(pool, _candles([now - timedelta(hours=3)]))
    # mark budget is 15min; fresh row -> not stale
    await store.insert_marks(pool, [(settings.venue, "BTC", now - timedelta(minutes=1),
                                     "100.0", "99.9")])
    await datahealth.refresh(pool, symbols=["BTC"], now=now)

    assert (await _health_row(pool, "candles"))["stale"] is True
    assert (await _health_row(pool, "mark"))["stale"] is False


async def test_missing_channel_is_stale_and_upserts(pool):
    now = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
    await datahealth.refresh(pool, symbols=["BTC"], now=now)
    row = await _health_row(pool, "book")
    assert row["stale"] is True and row["last_ts"] is None

    # second refresh over the same unique key updates instead of duplicating
    await datahealth.refresh(pool, symbols=["BTC"], now=now + timedelta(minutes=1))
    async with pool.acquire() as conn:
        n = await conn.fetchval("SELECT count(*) FROM data_health WHERE symbol='BTC'")
    assert n == 5, "one row per channel, upserted"
