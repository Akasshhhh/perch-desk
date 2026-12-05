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

-- --- C2: runs / agents / decisions, per docs/CONTRACTS.md ---

CREATE TABLE IF NOT EXISTS runs (
    id            uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    as_of         timestamptz NOT NULL,
    symbol        text        NOT NULL,
    network       text        NOT NULL DEFAULT 'paper',
    model_profile text        NOT NULL DEFAULT 'free',
    status        text        NOT NULL DEFAULT 'queued',
    chop_score    numeric(5,2),
    tokens_in     bigint      NOT NULL DEFAULT 0,
    tokens_out    bigint      NOT NULL DEFAULT 0,
    cost_usd      numeric     NOT NULL DEFAULT 0,
    started_at    timestamptz NOT NULL DEFAULT now(),
    finished_at   timestamptz,
    error         text
);

CREATE TABLE IF NOT EXISTS agent_outputs (
    id         uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    run_id     uuid        NOT NULL REFERENCES runs(id),
    role       text        NOT NULL,
    stage      text        NOT NULL,
    model      text        NOT NULL,
    content    jsonb       NOT NULL,
    tokens_in  bigint      NOT NULL DEFAULT 0,
    tokens_out bigint      NOT NULL DEFAULT 0,
    cost_usd   numeric     NOT NULL DEFAULT 0,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS agent_outputs_run_idx ON agent_outputs (run_id);

CREATE TABLE IF NOT EXISTS chop_scores (
    run_id          uuid        NOT NULL REFERENCES runs(id),
    symbol          text        NOT NULL,
    as_of           timestamptz NOT NULL,
    score           numeric(5,2) NOT NULL,
    components      jsonb       NOT NULL,
    formula_version text        NOT NULL DEFAULT 'v1',
    UNIQUE (run_id, symbol)
);

CREATE TABLE IF NOT EXISTS decisions (
    id             uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    run_id         uuid        NOT NULL REFERENCES runs(id),
    intent_id      uuid,
    approved       boolean     NOT NULL,
    action         text        NOT NULL,
    final_notional numeric,
    reasons        jsonb       NOT NULL DEFAULT '[]',
    horizon_h      integer     NOT NULL DEFAULT 24,
    pnl_usd        numeric,
    fees_usd       numeric,
    funding_usd    numeric,
    scored_at      timestamptz
);
CREATE INDEX IF NOT EXISTS decisions_run_idx ON decisions (run_id);

-- PM memory: the last 50 scored decisions with outcomes, newest first.
CREATE OR REPLACE VIEW pm_memory AS
SELECT d.id, d.run_id, d.intent_id, d.approved, d.action, d.final_notional,
       d.reasons, d.horizon_h, d.pnl_usd, d.fees_usd, d.funding_usd,
       d.scored_at, r.symbol
FROM decisions d
JOIN runs r ON r.id = d.run_id
WHERE d.scored_at IS NOT NULL
ORDER BY d.scored_at DESC
LIMIT 50;

-- --- C3: risk gate, audit, kill switch, approvals, per docs/CONTRACTS.md ---

-- The C3 gate reads positions for its exposure/loss checks; the execution slice
-- (C4) is what fills this table. Empty positions = zero exposure until then.
CREATE TABLE IF NOT EXISTS positions (
    network          text        NOT NULL,
    symbol           text        NOT NULL,
    size             numeric     NOT NULL,
    entry_price      numeric,
    mark_price       numeric,
    liquidation_price numeric,
    unrealized_pnl   numeric,
    funding_paid     numeric,
    updated_at       timestamptz NOT NULL DEFAULT now(),
    UNIQUE (network, symbol)
);

CREATE TABLE IF NOT EXISTS gate_verdicts (
    id         uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    intent_id  uuid        NOT NULL,
    run_id     uuid        NOT NULL,
    network    text        NOT NULL,
    mode       text        NOT NULL,
    verdict    text        NOT NULL CHECK (verdict IN ('pass', 'reject')),
    checks     jsonb       NOT NULL,
    reasons    text[]      NOT NULL DEFAULT '{}',
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS gate_verdicts_intent_idx ON gate_verdicts (intent_id);

CREATE TABLE IF NOT EXISTS audit_log (
    id         bigserial  PRIMARY KEY,
    ts         timestamptz NOT NULL DEFAULT now(),
    actor      text        NOT NULL,
    actor_type text        NOT NULL CHECK (actor_type IN ('operator','agent','system','chat')),
    action     text        NOT NULL,
    network    text        NOT NULL,
    run_id     uuid,
    order_id   uuid,
    payload    jsonb
);
CREATE INDEX IF NOT EXISTS audit_log_run_idx ON audit_log (run_id);

CREATE TABLE IF NOT EXISTS kill_switch (
    network    text        PRIMARY KEY,
    engaged    boolean     NOT NULL DEFAULT false,
    flatten    boolean     NOT NULL DEFAULT false,
    engaged_at timestamptz,
    engaged_by text,
    reason     text,
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS approvals (
    intent_id       uuid        PRIMARY KEY,
    run_id          uuid        NOT NULL,
    status          text        NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending','approved','rejected','edited')),
    edited_notional numeric,
    decided_by      text,
    decided_at      timestamptz
);

-- gate_verdicts and audit_log are append-only: correct by appending, never by
-- editing history. The trigger raises on UPDATE/DELETE for every role, including
-- the current app role (`desk` also owns DDL for schema re-apply, so a REVOKE
-- would break startup here; the revoke lands with the production role split).
CREATE OR REPLACE FUNCTION forbid_mutation() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION '% on % is forbidden (append-only)', TG_OP, TG_TABLE_NAME;
END $$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS gate_verdicts_append_only ON gate_verdicts;
CREATE TRIGGER gate_verdicts_append_only
    BEFORE UPDATE OR DELETE ON gate_verdicts
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();

DROP TRIGGER IF EXISTS audit_log_append_only ON audit_log;
CREATE TRIGGER audit_log_append_only
    BEFORE UPDATE OR DELETE ON audit_log
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();
