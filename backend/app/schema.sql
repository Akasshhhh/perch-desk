-- C1 market-data tables, per docs/CONTRACTS.md. Idempotent: safe to run at every startup.
-- Market data is public mainnet data in every mode; trading tables (later slices) carry `network`.

CREATE TABLE IF NOT EXISTS candles (
    venue        text        NOT NULL,
    symbol       text        NOT NULL,
    interval     text        NOT NULL,
    ts           timestamptz NOT NULL,
    open         numeric     NOT NULL,
    high         numeric     NOT NULL,
    low          numeric     NOT NULL,
    close        numeric     NOT NULL,
    volume       numeric     NOT NULL,
    ingested_at  timestamptz NOT NULL DEFAULT now(),
    UNIQUE (venue, symbol, interval, ts)
);

CREATE TABLE IF NOT EXISTS funding_rates (
    venue        text        NOT NULL,
    symbol       text        NOT NULL,
    ts           timestamptz NOT NULL,
    rate         numeric     NOT NULL,
    mark_price   numeric,
    ingested_at  timestamptz NOT NULL DEFAULT now(),
    UNIQUE (venue, symbol, ts)
);

CREATE TABLE IF NOT EXISTS open_interest (
    venue        text        NOT NULL,
    symbol       text        NOT NULL,
    ts           timestamptz NOT NULL,
    oi            numeric     NOT NULL,
    ingested_at  timestamptz NOT NULL DEFAULT now(),
    UNIQUE (venue, symbol, ts)
);

CREATE TABLE IF NOT EXISTS mark_prices (
    venue        text        NOT NULL,
    symbol       text        NOT NULL,
    ts           timestamptz NOT NULL,
    mark_price   numeric     NOT NULL,
    oracle_price numeric,
    ingested_at  timestamptz NOT NULL DEFAULT now(),
    UNIQUE (venue, symbol, ts)
);

CREATE TABLE IF NOT EXISTS orderbook_snapshots (
    venue        text        NOT NULL,
    symbol       text        NOT NULL,
    ts           timestamptz NOT NULL,
    bids         jsonb       NOT NULL,
    asks         jsonb       NOT NULL,
    ingested_at  timestamptz NOT NULL DEFAULT now(),
    UNIQUE (venue, symbol, ts)
);

CREATE TABLE IF NOT EXISTS news_items (
    id            uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    source        text        NOT NULL,
    external_id   text        NOT NULL,
    published_at  timestamptz NOT NULL,
    ingested_at   timestamptz NOT NULL DEFAULT now(),
    headline      text        NOT NULL,
    body          text,
    url           text,
    symbols       text[]      NOT NULL DEFAULT '{}',
    raw           jsonb,
    UNIQUE (source, external_id)
);

CREATE TABLE IF NOT EXISTS data_health (
    venue        text        NOT NULL,
    symbol       text        NOT NULL,
    channel      text        NOT NULL,
    last_ts      timestamptz,
    gap_seconds  integer     NOT NULL DEFAULT 0,
    stale        boolean     NOT NULL DEFAULT true,
    checked_at   timestamptz NOT NULL DEFAULT now(),
    UNIQUE (venue, symbol, channel)
);

-- Backfill watermark per channel; completed_at is set only after a channel's window
-- inserts cleanly, so a killed run resumes from what it finished.
CREATE TABLE IF NOT EXISTS backfill_state (
    venue        text        NOT NULL,
    symbol       text        NOT NULL,
    channel      text        NOT NULL,
    from_ts      timestamptz NOT NULL,
    to_ts        timestamptz NOT NULL,
    completed_at timestamptz,
    UNIQUE (venue, symbol, channel)
);
