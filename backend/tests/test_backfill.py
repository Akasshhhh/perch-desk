"""Backfill: idempotency (same window twice -> identical counts, no duplicates) and
resumability (a killed run's missing rows are refetched, never duplicated)."""
import json
from datetime import UTC, datetime, timedelta

from conftest import FIXTURES, fixture_client

from app.backfill import run_backfill
from app.config import settings
from app.market import store

NOW = datetime(2026, 12, 5, 10, 47, 33, tzinfo=UTC)  # messy on purpose: anchor floors to 10:00
DAYS = 1
FX_CANDLES = json.loads((FIXTURES / "candles_btc.json").read_text())


def _expected_candles(from_ts: datetime, to_ts: datetime) -> int:
    return sum(1 for c in FX_CANDLES
               if from_ts <= store.ms_to_ts(c["t"]) < to_ts)


async def _counts(pool, from_ts: datetime, to_ts: datetime) -> tuple[int, int]:
    c = await store.count_window(pool, "candles", settings.venue, "BTC", from_ts, to_ts)
    f = await store.count_window(pool, "funding_rates", settings.venue, "BTC", from_ts, to_ts)
    return c, f


async def test_backfill_twice_identical_counts(pool):
    to_ts = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
    from_ts = to_ts - timedelta(days=DAYS)

    run1 = await run_backfill(pool, fixture_client(), ["BTC"], DAYS, now=NOW)
    total1 = await _counts(pool, from_ts, to_ts)
    assert run1["BTC"]["candles"] == _expected_candles(from_ts, to_ts)
    assert total1[0] > 0 and total1[1] > 0

    run2 = await run_backfill(pool, fixture_client(), ["BTC"], DAYS, now=NOW)
    total2 = await _counts(pool, from_ts, to_ts)

    assert run2 == run1, "second run must report identical counts"
    assert total2 == total1, "second run must not change row counts"

    async with pool.acquire() as conn:
        dup = await conn.fetchval(
            """SELECT count(*) FROM (
                 SELECT venue, symbol, interval, ts FROM candles
                 GROUP BY 1,2,3,4 HAVING count(*) > 1) x""")
        dup_f = await conn.fetchval(
            """SELECT count(*) FROM (
                 SELECT venue, symbol, ts FROM funding_rates
                 GROUP BY 1,2,3 HAVING count(*) > 1) x""")
    assert dup == 0 and dup_f == 0, "no duplicate unique keys anywhere"


async def test_backfill_window_anchored_to_current_hour(pool):
    to_ts = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
    await run_backfill(pool, fixture_client(), ["BTC"], DAYS, now=NOW)

    async with pool.acquire() as conn:
        max_ts = await conn.fetchval("SELECT max(ts) FROM candles")
        wm = await conn.fetchrow(
            "SELECT from_ts, to_ts FROM backfill_state WHERE channel='candles'")
    assert max_ts < to_ts, "the forming candle (>= anchor hour) must be excluded"
    assert wm["to_ts"] == to_ts, "watermark end is the anchored hour, not raw `now`"


async def test_resume_refetches_missing_rows_without_duplicates(pool):
    """Simulate a run killed mid-insert: watermark gone, rows missing -> rerun heals."""
    to_ts = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
    from_ts = to_ts - timedelta(days=DAYS)
    await run_backfill(pool, fixture_client(), ["BTC"], DAYS, now=NOW)
    expected = await _counts(pool, from_ts, to_ts)

    async with pool.acquire() as conn:
        # the kill: channel half-done — some rows landed, no watermark written
        await conn.execute("""DELETE FROM candles WHERE ts IN
                              (SELECT ts FROM candles ORDER BY ts DESC LIMIT 2)""")
        await conn.execute("DELETE FROM backfill_state WHERE channel='candles'")

    await run_backfill(pool, fixture_client(), ["BTC"], DAYS, now=NOW)
    healed = await _counts(pool, from_ts, to_ts)
    assert healed == expected, "rerun restores exactly the original rows"


async def test_network_marks_upsert_is_idempotent_and_network_scoped(pool):
    """`network_marks` is ONE latest row per (network, symbol): a second snapshot
    replaces it (never grows a history), and networks never see each other's mark."""
    from decimal import Decimal

    from app.market import network_marks as nm
    from app.tools import latest_mark

    class FakeRest:
        def __init__(self, mark):
            self.mark = mark

        async def snapshot_asset_ctxs(self, symbols):
            return [{"name": s, "ctx": {"markPx": self.mark, "oraclePx": self.mark}}
                    for s in symbols]

    await nm.snapshot(pool, "testnet", ["BTC", "ETH"], rest=FakeRest("120"))
    await nm.snapshot(pool, "testnet", ["BTC", "ETH"], rest=FakeRest("121"))
    rows = await pool.fetch(
        "SELECT network, symbol, mark_price FROM network_marks ORDER BY 1,2")
    assert [(r["network"], r["symbol"], r["mark_price"]) for r in rows] == [
        ("testnet", "BTC", Decimal("121")), ("testnet", "ETH", Decimal("121"))]

    await nm.snapshot(pool, "mainnet", ["BTC"], rest=FakeRest("100"))
    assert await pool.fetchval("SELECT count(*) FROM network_marks") == 3

    mark = await latest_mark(pool, "BTC", as_of=datetime.now(tz=UTC), network="testnet")
    assert mark["mark_price"] == "121"       # never the mainnet 100
