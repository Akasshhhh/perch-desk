"""One free RSS news source -> news_items. Run: python -m app.news

No API key. Items keep `published_at` (from the feed) and `ingested_at` (now),
so point-in-time reads filter on published_at and never see the future.
"""
import asyncio
import html
import json
import logging
import re
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from datetime import UTC, datetime

import httpx

from app.config import settings
from app.db import init_db
from app.market import store

log = logging.getLogger("news")

SOURCE = "cointelegraph"
TAG = re.compile(r"<[^>]+>")
# word-boundary keyword match so "sol" never matches "resolution"
SYMBOL_WORDS = {
    "BTC": r"\b(bitcoin|btc)\b",
    "ETH": r"\b(ethereum|ether|eth)\b",
    "SOL": r"\b(solana|sol)\b",
}


def _clean(text: str) -> str:
    return html.unescape(TAG.sub(" ", text or "")).strip()


def _symbols(text: str) -> list[str]:
    low = text.lower()
    return [sym for sym, pat in SYMBOL_WORDS.items() if re.search(pat, low)]


def parse_feed(xml_bytes: bytes, source: str = SOURCE) -> list[tuple]:
    """RSS 2.0 -> news row tuples (source, external_id, published_at, headline, body, url, symbols, raw)."""
    root = ET.fromstring(xml_bytes)
    rows = []
    for item in root.findall(".//item"):
        headline = _clean(item.findtext("title") or "")
        body = _clean(item.findtext("description") or "")
        url = (item.findtext("link") or "").strip()
        external_id = (item.findtext("guid") or url or headline).strip()
        pub = parsedate_to_datetime(item.findtext("pubDate") or "")
        if not headline or pub is None:
            continue
        if pub.tzinfo is None:
            pub = pub.replace(tzinfo=UTC)
        raw = json.dumps(
            {"title": headline, "link": url, "pubDate": item.findtext("pubDate"),
             "description": item.findtext("description")},
            default=str,
        )
        rows.append((source, external_id, pub, headline, body, url, _symbols(headline + " " + body), raw))
    return rows


async def ingest(pool, client: httpx.AsyncClient) -> int:
    """Fetch, parse, insert. Returns new-row count (0 if feed unchanged). Idempotent per (source, external_id)."""
    r = await client.get(settings.news_rss_url)
    r.raise_for_status()
    rows = parse_feed(r.content)
    async with pool.acquire() as conn:
        before = await conn.fetchval("SELECT count(*) FROM news_items WHERE source=$1", SOURCE)
    await store.insert_news(pool, rows)
    async with pool.acquire() as conn:
        after = await conn.fetchval("SELECT count(*) FROM news_items WHERE source=$1", SOURCE)
    log.info("news: %d items in feed, %d new", len(rows), after - before)
    return after - before


async def main_async() -> None:
    pool = await init_db()
    async with httpx.AsyncClient(
        timeout=15.0, headers={"user-agent": "desk-news/0.1"}, follow_redirects=True
    ) as client:
        new = await ingest(pool, client)
    await pool.close()
    print(f"news: {new} new items ingested")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main_async())
