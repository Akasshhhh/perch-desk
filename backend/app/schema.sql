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

-- The mark of the NETWORK an order targets. `mark_prices` is public MAINNET data in
-- every mode; a testnet order's price band, stop side and freshness must be checked
-- against the testnet book (a mainnet mark 0.1-0.4% away mis-placed a stop that fired
-- on placement live). One latest row per (network, symbol), upserted from that
-- network's public `/info` — never a history table, and the mainnet market tables are
-- untouched. Written by `python -m app.market.network_marks` / `make testnet-data`
-- and by the pipeline at run start.
CREATE TABLE IF NOT EXISTS network_marks (
    network      text        NOT NULL,
    venue        text        NOT NULL,
    symbol       text        NOT NULL,
    ts           timestamptz NOT NULL,
    mark_price   numeric     NOT NULL,
    oracle_price numeric,
    ingested_at  timestamptz NOT NULL DEFAULT now(),
    UNIQUE (network, symbol)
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

-- C4: the mark the gate evaluated (price + its data timestamp) travels with the
-- verdict, so paper fills and the latency sample reuse it instead of re-reading
-- "latest" at submit time (no look-ahead).
ALTER TABLE gate_verdicts ADD COLUMN IF NOT EXISTS mark_price numeric;
ALTER TABLE gate_verdicts ADD COLUMN IF NOT EXISTS data_ts    timestamptz;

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
    decided_at      timestamptz,
    claimed_at      timestamptz
);

-- C4: the executor must not run the same approval twice. `claimed_at` is the
-- atomic claim marker (one conditional UPDATE decides the winner); the partial
-- unique index on orders is the second line of defence.
ALTER TABLE approvals ADD COLUMN IF NOT EXISTS claimed_at timestamptz;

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

-- --- C4: execution, per docs/CONTRACTS.md ---

-- One row per venue order. `cloid` is derived from (intent_id, role, attempt) and
-- unique per network BEFORE any submit, so a timeout retry looks the order up by
-- cloid instead of creating a second one. `attempt` increments only after a
-- terminal venue state. `mark_ts` is the market-data timestamp the gate used —
-- paper fills and the latency sample read it, never "latest".
CREATE TABLE IF NOT EXISTS orders (
    id              uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    run_id          uuid,
    intent_id       uuid        NOT NULL,
    network         text        NOT NULL,
    venue           text        NOT NULL,
    symbol          text        NOT NULL,
    side            text        NOT NULL CHECK (side IN ('buy','sell')),
    order_type      text        NOT NULL CHECK (order_type IN ('market','limit')),
    tif             text        NOT NULL DEFAULT 'Gtc',
    size            numeric     NOT NULL,
    price           numeric,
    reduce_only     boolean     NOT NULL DEFAULT false,
    leverage        numeric,
    stop_price      numeric,
    take_profit     numeric,
    cloid           text        NOT NULL,
    venue_oid       text,
    state           text        NOT NULL DEFAULT 'intent'
        CHECK (state IN ('intent','checked','submitted','acknowledged',
                         'partially_filled','filled','cancelled','rejected','expired')),
    reject_reason   text,
    latency_ms      integer,
    gate_verdict_id uuid,
    mark_ts         timestamptz,
    order_role      text        NOT NULL DEFAULT 'entry'
        CHECK (order_role IN ('entry','stop','close')),
    parent_order_id uuid        REFERENCES orders(id),
    filled_size     numeric     NOT NULL DEFAULT 0,
    avg_fill_price  numeric,
    attempt         integer     NOT NULL DEFAULT 0,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (network, cloid)
);
CREATE INDEX IF NOT EXISTS orders_intent_idx ON orders (intent_id);
CREATE INDEX IF NOT EXISTS orders_network_state_idx ON orders (network, state);

-- At most ONE live ENTRY order per (network, intent_id): a double approve or a
-- restart racing the executor loses at the database, not in application logic.
CREATE UNIQUE INDEX IF NOT EXISTS orders_one_live_entry
    ON orders (network, intent_id)
    WHERE order_role = 'entry'
      AND state NOT IN ('cancelled','rejected','expired');

CREATE TABLE IF NOT EXISTS order_events (
    id         bigserial   PRIMARY KEY,
    order_id   uuid        NOT NULL REFERENCES orders(id),
    from_state text,
    to_state   text        NOT NULL,
    reason     text,
    payload    jsonb,
    ts         timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS order_events_order_idx ON order_events (order_id);

CREATE TABLE IF NOT EXISTS fills (
    id             bigserial   PRIMARY KEY,
    order_id       uuid        NOT NULL REFERENCES orders(id),
    network        text        NOT NULL,
    venue_fill_id  text        NOT NULL,
    price          numeric     NOT NULL,
    size           numeric     NOT NULL,
    fee_usd        numeric     NOT NULL DEFAULT 0,
    ts             timestamptz NOT NULL DEFAULT now(),
    UNIQUE (network, venue_fill_id)
);
CREATE INDEX IF NOT EXISTS fills_order_idx ON fills (order_id);

CREATE TABLE IF NOT EXISTS latency_samples (
    id              bigserial   PRIMARY KEY,
    order_id        uuid        NOT NULL REFERENCES orders(id),
    network         text        NOT NULL,
    market_data_ts  timestamptz NOT NULL,
    ack_ts          timestamptz NOT NULL,
    latency_ms      integer     NOT NULL
);
CREATE INDEX IF NOT EXISTS latency_samples_network_idx ON latency_samples (network);
-- Two numbers per ack, both ending at the same local ack clock:
--   latency_ms    spec metric: gate market-data ts -> venue ack (stored above)
--   venue_rtt_ms  pure venue round trip: submit start -> venue ack
-- ADD COLUMN IF NOT EXISTS so an existing DB migrates instead of needing a rebuild.
ALTER TABLE latency_samples ADD COLUMN IF NOT EXISTS submit_ts timestamptz;
ALTER TABLE latency_samples ADD COLUMN IF NOT EXISTS venue_rtt_ms integer;

-- Every reconcile run records what it saw. Never overwrites local order state —
-- diffs are resolved by an operator (resolved_by/resolved_at), history is kept.
CREATE TABLE IF NOT EXISTS reconciliations (
    id          bigserial   PRIMARY KEY,
    network     text        NOT NULL,
    started_at  timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    diffs       jsonb       NOT NULL DEFAULT '{}',
    resolved_by text,
    resolved_at timestamptz
);

-- Operator-only mainnet unlock with a TTL. The static `locked: true` in
-- config/risk.mainnet.yaml stays the hard floor; gate check 2 passes only when a
-- non-expired row exists here, written by the operator API (or CLI) and audited.
CREATE TABLE IF NOT EXISTS network_unlocks (
    id          bigserial   PRIMARY KEY,
    network     text        NOT NULL,
    unlocked_by text        NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    expires_at  timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS network_unlocks_network_idx ON network_unlocks (network, expires_at);

-- order_events is the execution history: append-only, same rule as the audit log.
DROP TRIGGER IF EXISTS order_events_append_only ON order_events;
CREATE TRIGGER order_events_append_only
    BEFORE UPDATE OR DELETE ON order_events
    FOR EACH ROW EXECUTE FUNCTION forbid_mutation();

-- C6 chat: one row per turn (tokens/cost recorded per turn, per profile) and the
-- single-use confirm cards for chat write intents. Chat NEVER writes an order or a
-- limit directly: a confirm card executes an allow-listed action through the same
-- gate/approvals/kill paths, and a typed "yes" is only ever text.
CREATE TABLE IF NOT EXISTS chat_turns (
    id          bigserial   PRIMARY KEY,
    created_at  timestamptz NOT NULL DEFAULT now(),
    profile     text        NOT NULL,
    model       text        NOT NULL,
    run_id      uuid,
    prompt      text        NOT NULL,
    answer      text,
    tool_calls  jsonb       NOT NULL DEFAULT '[]',
    sources     jsonb       NOT NULL DEFAULT '[]',
    refusal     text,
    tokens_in   integer     NOT NULL DEFAULT 0,
    tokens_out  integer     NOT NULL DEFAULT 0,
    cost_usd    numeric     NOT NULL DEFAULT 0,
    latency_ms  integer,
    error       text
);
CREATE INDEX IF NOT EXISTS chat_turns_created_idx ON chat_turns (created_at);

-- A confirm card: single-use (used_at), expiring (expires_at), bound to one
-- action + network + args. `/api/chat/confirm` claims it with one conditional
-- UPDATE, so a double click or a stale card loses.
CREATE TABLE IF NOT EXISTS chat_confirms (
    confirm_id   uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    created_at   timestamptz NOT NULL DEFAULT now(),
    expires_at   timestamptz NOT NULL,
    network      text        NOT NULL,
    action       text        NOT NULL,
    args         jsonb       NOT NULL,
    summary      jsonb       NOT NULL,
    requested_by text        NOT NULL DEFAULT 'chat',
    used_at      timestamptz,
    used_by      text,
    result       jsonb
);
CREATE INDEX IF NOT EXISTS chat_confirms_expiry_idx ON chat_confirms (expires_at);
