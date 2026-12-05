"""Hyperliquid public mainnet REST client (read-only `/info` POSTs, no key).

Inject `transport=` (httpx.MockTransport) in tests so no live network is hit.
"""
import asyncio
import logging

import httpx

log = logging.getLogger("market.rest")

MAX_TRIES = 6
BASE_BACKOFF_S = 0.5
CALL_PAUSE_S = 0.25  # brief sleep between calls: stay well under rate limits


class HyperliquidError(RuntimeError):
    pass


class HyperliquidRest:
    def __init__(self, base_url: str, transport: httpx.AsyncBaseTransport | None = None):
        self._client = httpx.AsyncClient(
            base_url=base_url, transport=transport, timeout=15.0
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _post_info(self, payload: dict) -> object:
        """POST /info with exponential backoff on 429/5xx and network errors."""
        for attempt in range(1, MAX_TRIES + 1):
            status: int | None = None
            try:
                r = await self._client.post("/info", json=payload)
                status = r.status_code
                if status == 200:
                    return r.json()
                retryable = status == 429 or status >= 500
            except httpx.HTTPError:
                retryable = True
            if not retryable or attempt == MAX_TRIES:
                raise HyperliquidError(
                    f"info call failed: type={payload.get('type')} "
                    f"attempt={attempt} status={status if status is not None else 'network-error'}"
                )
            await asyncio.sleep(BASE_BACKOFF_S * 2 ** (attempt - 1))
        raise HyperliquidError("unreachable")

    # --- typed methods (raw venue field names preserved) ---

    async def candles(self, symbol: str, interval: str, start_ms: int,
                      end_ms: int | None = None) -> list[dict]:
        """1h candleSnapshot: [{t, T, s, i, o, c, h, l, v, n}] — t/T in epoch ms."""
        req: dict = {"coin": symbol, "interval": interval, "startTime": start_ms}
        if end_ms is not None:
            req["endTime"] = end_ms
        return await self._post_info({"type": "candleSnapshot", "req": req})

    async def funding_history(self, symbol: str, start_ms: int,
                             end_ms: int | None = None) -> list[dict]:
        """Per-coin funding history: [{coin, fundingRate, premium, time}] — time in epoch ms."""
        payload: dict = {"type": "fundingHistory", "coin": symbol, "startTime": start_ms}
        if end_ms is not None:
            payload["endTime"] = end_ms
        return await self._post_info(payload)

    async def meta_and_asset_ctxs(self) -> tuple[dict, list[dict]]:
        """Perp meta + asset contexts: mark, oracle, funding, OI per coin."""
        meta, ctxs = await self._post_info({"type": "metaAndAssetCtxs"})
        return meta, ctxs

    async def l2_book(self, symbol: str) -> dict:
        """Order book: {coin, time, levels: [bids, asks]}."""
        return await self._post_info({"type": "l2Book", "coin": symbol})

    async def snapshot_asset_ctxs(self, symbols: list[str]) -> list[dict]:
        """Trim metaAndAssetCtxs to `symbols`, pairing each name with its ctx."""
        meta, ctxs = await self.meta_and_asset_ctxs()
        universe = meta["universe"]
        return [
            {"name": universe[i]["name"], "ctx": ctxs[i]}
            for i in range(len(universe))
            if universe[i]["name"] in symbols
        ]
