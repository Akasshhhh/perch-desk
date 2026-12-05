"""Live market feed: WS -> Postgres. Run: python -m app.market.live

Persists candle (forming candle upserts; first message of each hour captures the open),
asset contexts (mark/OI/funding) and book snapshots, throttled to one write per
symbol+channel per minute. Hourly candles get their final values from backfill reruns.

# ponytail: 60s in-memory throttle; make it configurable if the desk ever needs
# tick-level book history.
"""
import asyncio
import logging
from datetime import UTC, datetime

from app.config import settings
from app.db import init_db
from app.market import store, ws

log = logging.getLogger("market.live")

WRITE_EVERY_S = 60.0
_last_write: dict[tuple, datetime] = {}


def _due(key: tuple, now: datetime) -> bool:
    last = _last_write.get(key)
    if last is None or (now - last).total_seconds() >= WRITE_EVERY_S:
        _last_write[key] = now
        return True
    return False


def subscriptions(symbols: list[str]) -> list[dict]:
    subs = []
    for s in symbols:
        subs.append({"type": "candle", "coin": s, "interval": "1h"})
        subs.append({"type": "activeAssetCtx", "coin": s})
        subs.append({"type": "l2Book", "coin": s})
    return subs


async def handle_message(pool, msg: dict) -> None:
    now = datetime.now(tz=UTC)
    channel, data = msg["channel"], msg["data"]
    venue = settings.venue

    if channel == "candle":
        symbol = data["s"]
        # first message of a new candle always writes (captures the true open);
        # repeats within the same candle are throttled
        key = ("candle", symbol, data["t"])
        last = _last_write.get(key)
        if last is None or (now - last).total_seconds() >= WRITE_EVERY_S:
            _last_write[key] = now
            await store.insert_candles(pool, [store.candle_row(venue, symbol, data)], upsert=True)

    elif channel == "activeAssetCtx":
        symbol = data["coin"]
        if _due(("ctx", symbol), now):
            rows = store.ctx_rows(venue, symbol, data["ctx"], now)
            await store.insert_marks(pool, [rows["mark"]])
            await store.insert_oi(pool, [rows["oi"]])
            await store.insert_funding(pool, [rows["funding"]])

    elif channel == "l2Book":
        symbol = data["coin"]
        if _due(("book", symbol), now):
            await store.insert_books(pool, [store.book_row(venue, symbol, data)])


async def main_async() -> None:
    pool = await init_db()
    log.info("live feed starting: %s on %s", settings.symbols, settings.hl_ws_url)
    try:
        await ws.run_forever(
            settings.hl_ws_url,
            subscriptions(settings.symbols),
            lambda msg: handle_message(pool, msg),
        )
    finally:
        await pool.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        asyncio.run(main_async())
    except KeyboardInterrupt:
        log.info("live feed stopped")
