"""Async Hyperliquid WS: subscribe once, survive disconnects.

`run_forever` reconnects with exponential backoff (1s -> 60s) and re-sends every
subscription after each reconnect. Message errors never kill the loop.
"""
import asyncio
import json
import logging
from collections.abc import Awaitable, Callable

import websockets

log = logging.getLogger("market.ws")

BACKOFF_BASE_S = 1.0
MAX_BACKOFF_S = 60.0


async def run_forever(
    url: str,
    subscriptions: list[dict],
    on_message: Callable[[dict], Awaitable[None]],
    stop_event: asyncio.Event | None = None,
) -> None:
    """Run until stop_event is set. on_message receives every data message (channel != pong)."""
    backoff = BACKOFF_BASE_S
    while not (stop_event and stop_event.is_set()):
        try:
            async with websockets.connect(url, ping_interval=20, ping_timeout=20) as ws:
                for sub in subscriptions:
                    await ws.send(json.dumps({"method": "subscribe", "subscription": sub}))
                log.info("ws connected: %d subscriptions", len(subscriptions))
                backoff = BACKOFF_BASE_S  # healthy connection resets the backoff
                async for raw in ws:
                    msg = json.loads(raw)
                    if msg.get("channel") in ("pong", "subscriptionResponse"):
                        continue
                    try:
                        await on_message(msg)
                    except Exception:  # noqa: BLE001 — a bad message must not kill the feed
                        log.exception("ws message handler failed: %s", str(msg)[:200])
        except (websockets.WebSocketException, OSError, asyncio.TimeoutError) as e:
            log.warning("ws dropped (%s); reconnecting in %.0fs", e, backoff)
        if stop_event and stop_event.is_set():
            return
        await asyncio.sleep(backoff)
        backoff = min(backoff * 2, MAX_BACKOFF_S)
