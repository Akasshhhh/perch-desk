# TOUR.md — Function map for the demo video

Every important function in the project, with its purpose. **Each slice appends its section here** so this file is demo-ready at all times. Format: `function` — `file:line` — what it does / why it matters.

## C1 — Market data, point in time

### Database plumbing — `app/db.py`
- `dsn` / `create_pool` / `init_db` — `db.py:11,21,30` — connection helpers; `init_db` applies the schema idempotently at startup (safe on every boot).
- `apply_schema` — `db.py:25` — runs `app/schema.sql`; the 8 CONTRACTS tables with their unique keys live there.
- `wait_for_db` — `db.py:38` — retry loop so the API waits for the compose `db` healthcheck instead of crashing.

### Venue REST client — `app/market/rest.py`
- `HyperliquidRest._post_info` — `rest.py:30` — **the rate-limit heart**: every venue call goes through this one POST wrapper with exponential backoff on 429/5xx. Demo: point here when explaining "we stay inside documented limits".
- `candles` — `rest.py:52` — OHLCV snapshot for a window (used by backfill).
- `funding_history` — `rest.py:60` — per-coin funding history, paged because the venue caps at 500 rows/call.
- `meta_and_asset_ctxs` — `rest.py:68` — universe + per-coin context (mark, OI, funding) in one call.
- `l2_book` — `rest.py:73` — order book snapshot.

### Raw → row mapping and inserts — `app/market/store.py`
- `candle_row` / `funding_row` / `ctx_rows` / `book_row` — venue JSON → DB tuples.
- `insert_candles(upsert=)` — `store.py:39` — **idempotency #1**: backfill path uses `ON CONFLICT DO NOTHING`; the live-feed path upserts the forming candle. (The `fix(data)` commit `ddbe6c9` — a real bug the smoke run caught — lives here.)
- `insert_funding/oi/marks/books/news` — `store.py:64-86` — all `ON CONFLICT DO NOTHING`; dedupe keys are the table uniques.
- `count_window` — `store.py:97` — row counts for a window; powers the "run backfill twice → identical counts" done-check.

### Live WebSocket feed — `app/market/ws.py`, `app/market/live.py`
- `run_forever` — `ws.py:19` — **the resilience heart**: subscribe, read, reconnect with 1s→60s exponential backoff, resubscribe after any disconnect.
- `subscriptions` — `live.py:32` — candle + asset-context + book subscriptions per symbol.
- `handle_message` — `live.py:41` — persists each WS message (throttled per symbol/channel; forming candles upserted).
- `main_async` — `live.py:70` — entrypoint: `python -m app.market.live`.

### News — `app/news.py`
- `parse_feed` — `news.py:42` — RSS XML → rows; **keeps `published_at` (publication time) separate from `ingested_at`** — point here for the point-in-time story.
- `_symbols` — `news.py:37` — tags items with BTC/ETH/SOL mentions.
- `ingest` — `news.py:67` — fetch + dedupe on `source + external_id`; reruns insert 0 rows.

### Backfill — `app/backfill.py`
- `hour_floor` — `backfill.py:29` — **anchors the window end to the current hour** so a rerun covers the exact same window (this is what makes the double-run test identical).
- `channel_done` / `mark_done` — `backfill.py:37,47` — watermark reads/writes on `backfill_state` per (venue, symbol, channel) — the **resume** mechanism: kill it midway, rerun, it picks up where it stopped.
- `backfill_symbol` — `backfill.py:58` — one symbol's 30 days of candles + funding (funding paged in 20-day chunks).
- `run_backfill` — `backfill.py:97` — orchestrates all symbols, prints per-channel inserted/total counts.
- `main` — `backfill.py:118` — CLI: `python -m app.backfill --days 30 --symbols BTC,ETH,SOL`.

### Gap & stale detection — `app/datahealth.py`
- `refresh` — `datahealth.py:41` — per (venue, symbol, channel): computes the largest hourly gap and the age of the last row, writes `data_health`. Feeds `GET /api/data-health` and later the UI's stale markers.

### Point-in-time tools — `app/tools.py` *(this is the file C2's agents will call)*
- `candles / funding / open_interest / mark_prices / orderbook / news` — `tools.py:19-86` — every function takes a **required kw-only `as_of`** and filters `ts <= as_of` (news: `published_at <= as_of`) server-side. No function can default to "now" and leak look-ahead data.

### API — `app/api.py`
- `health` — `api.py:40` — liveness + DB + feed freshness.
- `data_health` — `api.py:60` — gaps and stale channels (UI reads this).
- `market` — `api.py:72` — `GET /api/market/{symbol}?as_of=` — the one endpoint a demo viewer can hit in a browser to see point-in-time data.

### Demo cues (what to show on camera for C1)
1. Run backfill twice → identical counts (b + SQL `HAVING count(*)>1` returning 0 rows).
2. Ctrl-C mid-backfill, rerun → watermark resumes, no duplicates.
3. `curl /api/market/BTC?as_of=<yesterday 12:00Z>` → nothing stamped after it; without `as_of` → current rows.
4. Kill the WS feed and restart → reconnect + resubscribe log line.
5. Show `tools.py` — the required `as_of` argument is the whole point-in-time guarantee in one screenshot.

> C2+ sections get appended here as each slice lands.
