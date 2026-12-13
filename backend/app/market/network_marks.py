"""Snapshot one network's own public mark prices into `network_marks`.

Market data (candles/funding/OI/`mark_prices`) is public MAINNET data in every mode,
but an order's price checks must use the mark of the NETWORK it targets: a mainnet
mark 0.1-0.4% away from the testnet book mis-places the gate's price band and the
trader's stop — a 1% stop fired on placement live.

This reads that network's public `/info metaAndAssetCtxs` (no key, no signing) and
upserts ONE latest row per (network, symbol). Paper and mainnet keep reading
`mark_prices`; existing market tables are never touched.

    python -m app.market.network_marks --network testnet --symbols BTC,ETH,SOL

`make testnet-data` runs exactly this before a testnet run; `run_one` also snapshots
at run start so a run never rejects merely because nobody ran the CLI. The gate
itself makes no network calls — it only reads what this wrote.
"""
import argparse
import asyncio
import logging
from datetime import UTC, datetime

import asyncpg

from app.config import settings
from app.db import init_db
from app.market import store
from app.market.rest import HyperliquidRest

log = logging.getLogger("market.network_marks")

NETWORKS = ("testnet", "mainnet")


def rest_url(network: str) -> str:
    """The network's own public REST endpoint (no key needed for `/info`)."""
    if network == "testnet":
        return settings.hl_testnet_rest_url
    if network == "mainnet":
        return settings.hl_mainnet_rest_url
    raise ValueError(f"network_marks covers testnet/mainnet, not {network}")


async def snapshot(pool: asyncpg.Pool, network: str, symbols: list[str], *,
                   rest: HyperliquidRest | None = None,
                   ts: datetime | None = None) -> dict[str, str | None]:
    """Read the network's marks and upsert them. `ts` is the run's as_of when the
    pipeline calls this (clamped to now: a past as_of is never stamped forward)."""
    if network not in NETWORKS:
        raise ValueError(f"network_marks covers {NETWORKS}, not {network}")
    own = rest is None
    rest = rest or HyperliquidRest(rest_url(network))
    try:
        ctxs = await rest.snapshot_asset_ctxs(list(symbols))
    finally:
        if own:
            await rest.aclose()
    when = min(ts or datetime.now(tz=UTC), datetime.now(tz=UTC))
    rows, out = [], {}
    for c in ctxs:
        ctx = c["ctx"] or {}
        mark = ctx.get("markPx")
        if mark is None:
            continue
        out[c["name"]] = str(mark)
        rows.append((network, settings.venue, c["name"], when, mark,
                     ctx.get("oraclePx")))
    await store.upsert_network_marks(pool, rows)
    return out


async def snapshot_safe(pool: asyncpg.Pool, network: str, symbols: list[str], *,
                        ts: datetime | None = None) -> dict[str, str | None] | None:
    """Snapshot for a run start (testnet/mainnet only). A venue outage is logged and
    swallowed: the run proceeds and the gate's freshness check rejects honestly
    against a missing target mark — a snapshot failure must never crash a run."""
    if network not in NETWORKS:
        return None
    try:
        return await snapshot(pool, network, symbols, ts=ts)
    except Exception:  # noqa: BLE001 — the gate is the authority on missing data
        log.exception("target-network mark snapshot failed for %s", network)
        return None


async def _main_async(network: str, symbols: list[str]) -> dict[str, str | None]:
    pool = await init_db()
    try:
        return await snapshot(pool, network, symbols)
    finally:
        await pool.close()


def main() -> None:
    ap = argparse.ArgumentParser(description="Snapshot a network's public mark prices")
    ap.add_argument("--network", choices=NETWORKS, default="testnet")
    ap.add_argument("--symbols", type=lambda s: s.split(","), default=settings.symbols)
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    marks = asyncio.run(_main_async(args.network, args.symbols))
    print(f"{args.network} marks: {marks}")


if __name__ == "__main__":
    main()
