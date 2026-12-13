"""Point in time: a query as of T returns zero rows stamped after T — in every tool."""
import inspect
from datetime import UTC, datetime, timedelta

import pytest

from app import tools
from app.config import settings
from app.market import store

T0 = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
T1 = T0 + timedelta(hours=1)
T2 = T0 + timedelta(hours=2)


async def test_every_tool_requires_as_of():
    """No tool may default to now: `as_of` is a required keyword in every read tool."""
    for fn in (tools.candles, tools.funding, tools.open_interest, tools.mark_prices,
               tools.orderbook, tools.news):
        param = inspect.signature(fn).parameters["as_of"]
        assert param.default is inspect.Parameter.empty, f"{fn.__name__} defaults as_of"
        assert param.kind is inspect.Parameter.KEYWORD_ONLY, f"{fn.__name__} as_of not kw-only"


async def test_market_reads_as_of(pool):
    def candle(ts, close):
        return (settings.venue, "BTC", "1h", ts, "1", "2", "0.5", close, "10")
    await store.insert_candles(pool, [candle(T0, "100"), candle(T1, "110"), candle(T2, "120")])
    await store.insert_funding(pool, [(settings.venue, "BTC", T0, "0.00001", None),
                                      (settings.venue, "BTC", T2, "0.00002", None)])

    # as_of T1: the T0 bucket closed AT T1 (returned); the T1 bucket is still open
    rows = await tools.candles(pool, "BTC", as_of=T1)
    assert [r["ts"] for r in rows] == [T0.isoformat()]
    assert all(r["ts"] <= T1.isoformat() for r in rows), "a row stamped after as_of leaked"

    f = await tools.funding(pool, "BTC", as_of=T1)
    assert [r["ts"] for r in f] == [T0.isoformat()], "funding row after as_of leaked"

    empty = await tools.candles(pool, "BTC", as_of=T0 - timedelta(seconds=1))
    assert empty == []


async def test_candles_exclude_the_in_progress_bucket(pool):
    """A live feed mutates the forming bucket after a historical `as_of`: it is not
    a point-in-time row. `ts + interval > as_of` is excluded, not returned."""
    def candle(ts, close):
        return (settings.venue, "BTC", "1h", ts, "1", "2", "0.5", close, "10")
    await store.insert_candles(pool, [candle(T0, "100"), candle(T1, "110")])

    mid = T1 + timedelta(minutes=30)                 # T1's hour is still forming
    assert [r["ts"] for r in await tools.candles(pool, "BTC", as_of=mid)] == \
        [T0.isoformat()]
    closed = T1 + timedelta(hours=1)                 # T1's hour has closed
    assert [r["ts"] for r in await tools.candles(pool, "BTC", as_of=closed)] == \
        [T0.isoformat(), T1.isoformat()]


async def test_news_reads_as_of_published_at(pool):
    rows = [
        ("src", "a", T0, "early headline", "body", "http://a", ["BTC"], "{}"),
        ("src", "b", T2, "late headline", "body", "http://b", ["BTC"], "{}"),
    ]
    await store.insert_news(pool, rows)

    early = await tools.news(pool, as_of=T1)
    assert len(early) == 1 and early[0]["headline"] == "early headline"
    assert all(r["published_at"] <= T1.isoformat() for r in early)

    late = await tools.news(pool, as_of=T2)
    assert len(late) == 2
    none = await tools.news(pool, as_of=T0 - timedelta(seconds=1))
    assert none == []


@pytest.mark.parametrize("fn", [tools.candles, tools.funding, tools.open_interest,
                                tools.mark_prices, tools.orderbook])
async def test_tools_on_empty_db_return_empty(pool, fn):
    """as_of filtering is the only path; empty tables must not raise."""
    out = await fn(pool, "BTC", as_of=T2)
    assert out == []
