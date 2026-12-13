"""C3 risk gate: every limit rejects with its reason; append-only audit; kill
switch round trip; approvals; mainnet lock; config is the only source of limits.
DB-backed (pool fixture skips without postgres). Zero LLM anywhere in here.
"""
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import asyncpg
import pytest
import yaml

from app.agents.persist import insert_agent_output, insert_run
from app.agents.providers import Budget, FakeProvider, ProviderSet, Usage
from app.agents.runner import hour_trunc, run_one
from app.config import settings
from app.contracts import OrderIntent
from app.market import store
from app.risk import approvals, kill
from app.risk import limits as limits_mod
from app.risk.gate import CHECK_NAMES
from app.risk.gate import gate as run_gate
from app.risk.limits import load_limits

V = settings.venue
NOW = datetime.now(tz=UTC)
NET = settings.network


def mk_intent(**over) -> OrderIntent:
    base = dict(
        intent_id=uuid4(), run_id=uuid4(), as_of=NOW, symbol="BTC", side="buy",
        notional_usd=Decimal("500"), order_type="market", limit_price=None,
        leverage=Decimal("2"), stop_loss=Decimal("98"), take_profit=Decimal("106"),
        reduce_only=False, time_in_force="Gtc", thesis="offline bull thesis text",
        invalidation="close below the stop ends the thesis")
    base.update(over)
    return OrderIntent(**base)


async def seed_fresh(pool, symbol="BTC", at=NOW, close="100"):
    """Fresh candle + mark at `at` so freshness and price-band checks pass."""
    await store.insert_candles(pool, [(V, symbol, "1h", at, "99", "101", "98", close, "10")])
    await store.insert_marks(pool, [(V, symbol, at, close, None)])


async def seed_position(pool, symbol="BTC", *, size="5", mark="100", pnl="0",
                        network=NET):
    await pool.execute(
        """INSERT INTO positions (network, symbol, size, entry_price, mark_price,
           unrealized_pnl) VALUES ($1,$2,$3,$4,$5,$6)""",
        network, symbol, size, mark, mark, pnl)


async def seed_network_mark(pool, network="testnet", symbol="BTC", at=NOW, mark="100"):
    """The target network's own mark — the only price a testnet gate may read."""
    await store.upsert_network_marks(pool, [(network, V, symbol, at, mark, None)])


def reason_of(verdict, name: str) -> str:
    return next(c.reason for c in verdict.checks if c.name == name)


# --- one rejection test per check, each with the expected reason ---


async def test_kill_switch_rejects_even_when_all_else_passes(pool):
    await seed_fresh(pool)
    await kill.engage(pool, NET, actor="operator", reason="volatile tape")
    v = await run_gate(pool, mk_intent())
    assert v.verdict == "reject"
    assert "kill_switch" in reason_of(v, "kill_switch")
    assert all(c.ok for c in v.checks if c.name != "kill_switch")
    # engaging is audited
    assert await pool.fetchval(
        "SELECT count(*) FROM audit_log WHERE action='kill_switch_engage'") == 1
    # re-arm clears it and the same intent now passes
    await kill.re_arm(pool, NET, actor="operator", reason="operator resume")
    v2 = await run_gate(pool, mk_intent())
    assert v2.verdict == "pass"
    assert await pool.fetchval(
        "SELECT count(*) FROM audit_log WHERE action='kill_switch_re_arm'") == 1


async def test_mainnet_locked_rejects_while_locked(pool, monkeypatch):
    await seed_fresh(pool)
    monkeypatch.setattr(settings, "network", "mainnet")
    v = await run_gate(pool, mk_intent(notional_usd=Decimal("100")))  # inside the mainnet cap
    assert v.verdict == "reject"
    assert "locked" in reason_of(v, "network_locked").lower()
    assert all(c.ok for c in v.checks if c.name != "network_locked")


async def test_symbol_outside_allowlist_rejects(pool, monkeypatch, tmp_path):
    cfg = yaml.safe_load((limits_mod.CONFIG_DIR / "risk.paper.yaml").read_text())
    cfg["symbol_allowlist"] = ["BTC"]
    (tmp_path / "risk.paper.yaml").write_text(yaml.safe_dump(cfg))
    monkeypatch.setattr(limits_mod, "CONFIG_DIR", tmp_path)
    await seed_fresh(pool, symbol="ETH")
    v = await run_gate(pool, mk_intent(symbol="ETH"))
    assert v.verdict == "reject"
    assert "symbol_allowlist" in reason_of(v, "symbol_allowlist")
    assert all(c.ok for c in v.checks if c.name != "symbol_allowlist")


async def test_notional_above_max_and_below_venue_minimum_reject(pool):
    await seed_fresh(pool)
    big = await run_gate(pool, mk_intent(notional_usd=Decimal("999999")))
    assert big.verdict == "reject"
    assert "max_order_notional_usd" in reason_of(big, "order_notional")
    tiny = await run_gate(pool, mk_intent(notional_usd=Decimal("5")))
    assert tiny.verdict == "reject"
    assert "venue minimum" in reason_of(tiny, "order_notional")


async def test_a_dust_reduce_only_close_is_not_blocked_by_the_venue_minimum(pool):
    """Live: 0.0001 ETH (~$0.15) left after two 50% cuts, and the gate refused it —
    `order_notional: 0.15 below venue minimum 10`. A close that takes the WHOLE
    remainder reduces risk and the venue accepts it, so the gate must not be what
    strands it."""
    await seed_fresh(pool, symbol="ETH", close="1500")
    await seed_position(pool, symbol="ETH", size="0.0001", mark="1500")
    v = await run_gate(pool, mk_intent(symbol="ETH", side="sell", reduce_only=True,
                                       notional_usd=Decimal("0.15")))
    assert v.verdict == "pass", v.reasons
    check = next(c for c in v.checks if c.name == "order_notional")
    assert check.ok and "closes the whole position" in check.limit

    # the exemption is for REDUCING orders only: a reduce-only order that would add
    # to the position is still refused, and does not sneak past the minimum
    add = await run_gate(pool, mk_intent(symbol="ETH", side="buy", reduce_only=True,
                                         notional_usd=Decimal("0.15")))
    assert add.verdict == "reject"
    assert "adds to the open position" in reason_of(add, "reduce_only_increase")
    assert "venue minimum" in reason_of(add, "order_notional")


async def test_a_sub_ten_partial_close_rejects_at_the_venue_minimum(pool):
    """Live: the venue enforces $10 on a PARTIAL reduce-only close too — it rejected a
    $5.38 half cut. Only a close that takes the whole remainder is exempt, so a
    partial cut this small must be refused by the gate (close all, or size up)."""
    await seed_fresh(pool, symbol="ETH", close="1500")
    await seed_position(pool, symbol="ETH", size="0.0072", mark="1500")   # $10.80 open
    v = await run_gate(pool, mk_intent(symbol="ETH", side="sell", reduce_only=True,
                                       notional_usd=Decimal("5.38")))     # 0.0036 left
    assert v.verdict == "reject"
    assert reason_of(v, "order_notional") == (
        "order_notional: below venue minimum for a partial close; close all or "
        "increase size")
    # the same position closed ALL still passes, and a $10.01+ partial passes
    whole = await run_gate(pool, mk_intent(symbol="ETH", side="sell", reduce_only=True,
                                           notional_usd=Decimal("10.80")))
    assert whole.verdict == "pass", whole.reasons
    big = await run_gate(pool, mk_intent(symbol="ETH", side="sell", reduce_only=True,
                                         notional_usd=Decimal("10.50")))
    assert big.verdict == "pass", big.reasons


async def test_a_stop_on_the_wrong_side_of_the_market_rejects(pool):
    """A long's stop above the mark fires the instant it rests — and the mainnet
    mark / testnet book divergence makes that an unintended immediate exit."""
    await seed_fresh(pool)                                    # mark 100
    # buy with the stop above the mark
    above = await run_gate(pool, mk_intent(stop_loss=Decimal("101")))
    assert above.verdict == "reject"
    assert reason_of(above, "stop_side") == (
        "stop_side: stop is on the wrong side of the market (mark 100)")
    # buy whose stop is below the mark but ABOVE the limit
    limit = await run_gate(pool, mk_intent(
        side="buy", order_type="limit", limit_price=Decimal("99"),
        stop_loss=Decimal("99.5")))
    assert limit.verdict == "reject"
    assert "stop is on the wrong side of the market (limit 99)" in reason_of(
        limit, "stop_side")
    # sell with the stop below the mark (a short's stop must be above)
    below = await run_gate(pool, mk_intent(side="sell", stop_loss=Decimal("99")))
    assert below.verdict == "reject"
    assert reason_of(below, "stop_side").startswith(
        "stop_side: stop is on the wrong side of the market")
    # correct sides pass: buy below, sell above
    for side, stop in (("buy", Decimal("99")), ("sell", Decimal("101"))):
        ok = await run_gate(pool, mk_intent(side=side, stop_loss=stop))
        assert ok.verdict == "pass", (side, [r for r in ok.reasons])
        assert next(c for c in ok.checks if c.name == "stop_side").ok is True


async def test_a_reduce_only_close_above_the_max_is_still_refused(pool, monkeypatch):
    """Closing risk is not a licence to break the cap: testnet's max is $2000."""
    monkeypatch.setattr(settings, "network", "testnet")
    await seed_fresh(pool, symbol="ETH", close="1500")
    await seed_position(pool, symbol="ETH", size="2", mark="1500", network="testnet")
    v = await run_gate(pool, mk_intent(symbol="ETH", side="sell", reduce_only=True,
                                       notional_usd=Decimal("2001")))
    assert v.verdict == "reject"
    assert "max_order_notional_usd" in reason_of(v, "order_notional")
    assert next(c for c in v.checks if c.name == "order_notional").ok is False


async def test_position_cap_rejects(pool):
    await seed_fresh(pool)
    # 150 units * mark 100 = 15000 pos notional; +500 order > 15000 cap
    await seed_position(pool, size="150", mark="100")
    v = await run_gate(pool, mk_intent())
    assert v.verdict == "reject"
    assert "max_position_per_symbol_usd" in reason_of(v, "position_cap")


async def test_total_exposure_cap_rejects(pool):
    await seed_fresh(pool)
    # ETH position alone = 30000; +500 BTC order > 30000 total cap
    await seed_position(pool, symbol="ETH", size="300", mark="100")
    v = await run_gate(pool, mk_intent())
    assert v.verdict == "reject"
    assert "max_total_exposure_usd" in reason_of(v, "total_exposure")


async def test_leverage_cap_rejects(pool):
    await seed_fresh(pool)
    v = await run_gate(pool, mk_intent(leverage=Decimal("11")))  # paper max 10
    assert v.verdict == "reject"
    assert "max_leverage" in reason_of(v, "leverage")


async def test_daily_loss_cap_rejects(pool):
    await seed_fresh(pool)
    await seed_position(pool, size="5", mark="100", pnl="-600")  # loss 600 > 500 cap
    v = await run_gate(pool, mk_intent())
    assert v.verdict == "reject"
    assert "max_daily_loss_usd" in reason_of(v, "daily_loss")


async def test_daily_loss_includes_realized_pnl_from_todays_closing_fills(pool):
    """A loss taken earlier today must not reset once the position is flat: the
    realized PnL of today's closing (reduce-only) fills counts against the cap."""
    await seed_fresh(pool)
    await seed_position(pool, size="0", pnl="0")          # flat, nothing unrealized
    order_id = await pool.fetchval(
        """INSERT INTO orders (intent_id, network, venue, symbol, side, order_type, tif,
                               size, cloid, state, order_role, reduce_only)
           VALUES (gen_random_uuid(), $1, 'hyperliquid', 'BTC', 'sell', 'market', 'Ioc',
                   60, '0xcloseloss', 'filled', 'close', true) RETURNING id""", NET)
    # sold 60 @ 90 against an entry of 100: realized -600 - 1 fee > the 500 cap
    await pool.execute(
        """INSERT INTO fills (order_id, network, venue_fill_id, price, size, fee_usd, ts)
           VALUES ($1, $2, 'realized-1', 90, 60, 1, now())""", order_id, NET)

    v = await run_gate(pool, mk_intent())
    assert v.verdict == "reject"
    check = next(c for c in v.checks if c.name == "daily_loss")
    assert "realized" in check.observed and "max_daily_loss_usd" in (check.reason or "")


async def test_profitable_fills_do_not_raise_the_daily_loss_reading(pool):
    await seed_fresh(pool)
    await seed_position(pool, size="0", pnl="0")
    order_id = await pool.fetchval(
        """INSERT INTO orders (intent_id, network, venue, symbol, side, order_type, tif,
                               size, cloid, state, order_role, reduce_only)
           VALUES (gen_random_uuid(), $1, 'hyperliquid', 'BTC', 'sell', 'market', 'Ioc',
                   60, '0xcloseprofit', 'filled', 'close', true) RETURNING id""", NET)
    await pool.execute(
        """INSERT INTO fills (order_id, network, venue_fill_id, price, size, fee_usd, ts)
           VALUES ($1, $2, 'realized-2', 110, 60, 1, now())""", order_id, NET)
    v = await run_gate(pool, mk_intent())
    assert next(c for c in v.checks if c.name == "daily_loss").ok


async def test_price_band_rejects_limit_far_from_mark(pool):
    await seed_fresh(pool)
    v = await run_gate(pool, mk_intent(order_type="limit", limit_price=Decimal("130")))
    assert v.verdict == "reject"
    assert "price_band" in reason_of(v, "price_band")


async def test_stale_market_data_rejects(pool):
    old = NOW - timedelta(hours=3)  # paper max age 2h
    await seed_fresh(pool, at=old)
    v = await run_gate(pool, mk_intent())
    assert v.verdict == "reject"
    assert "max_data_age_seconds" in reason_of(v, "data_freshness")


async def test_opening_order_without_stop_rejects(pool):
    await seed_fresh(pool)
    v = await run_gate(pool, mk_intent(stop_loss=Decimal("0")))
    assert v.verdict == "reject"
    assert "require_stop_on_open" in reason_of(v, "stop_on_open")


async def test_reduce_only_cannot_increase_exposure(pool):
    await seed_fresh(pool)
    # no position at all -> a reduce-only order has nothing to reduce
    none = await run_gate(pool, mk_intent(reduce_only=True))
    assert none.verdict == "reject"
    assert "no open position" in reason_of(none, "reduce_only_increase")
    # long position + reduce-only BUY would add to it
    await seed_position(pool, size="5", mark="100")
    add = await run_gate(pool, mk_intent(reduce_only=True, side="buy"))
    assert add.verdict == "reject"
    assert "adds to the open position" in reason_of(add, "reduce_only_increase")
    # long position + reduce-only SELL genuinely reduces -> full pass
    cut = await run_gate(pool, mk_intent(reduce_only=True, side="sell"))
    assert cut.verdict == "pass", [c.reason for c in cut.checks if not c.ok]


# --- append-only history ---


async def test_append_only_triggers_raise_on_update_and_delete(pool):
    from app.risk.audit import audit

    await audit(pool, actor="test", actor_type="system", action="smoke", network=NET)
    aid = await pool.fetchval("SELECT max(id) FROM audit_log")
    with pytest.raises(asyncpg.PostgresError):
        await pool.execute("UPDATE audit_log SET actor='x' WHERE id=$1", aid)
    with pytest.raises(asyncpg.PostgresError):
        await pool.execute("DELETE FROM audit_log WHERE id=$1", aid)

    await seed_fresh(pool)
    v = await run_gate(pool, mk_intent())
    with pytest.raises(asyncpg.PostgresError):
        await pool.execute("UPDATE gate_verdicts SET verdict='pass' WHERE intent_id=$1",
                           v.intent_id)
    with pytest.raises(asyncpg.PostgresError):
        await pool.execute("DELETE FROM gate_verdicts WHERE intent_id=$1", v.intent_id)


# --- approvals ---


async def test_pass_in_approval_mode_leaves_pending_ticket(pool):
    await seed_fresh(pool)
    v = await run_gate(pool, mk_intent())
    assert v.verdict == "pass" and v.mode == "approval"
    await approvals.create_pending(pool, v)
    row = await pool.fetchrow("SELECT * FROM approvals WHERE intent_id=$1", v.intent_id)
    assert row["status"] == "pending" and row["decided_by"] is None


async def test_auto_mode_skips_pending_ticket(pool, monkeypatch, tmp_path):
    cfg = yaml.safe_load((limits_mod.CONFIG_DIR / "risk.paper.yaml").read_text())
    cfg["mode"] = "auto"
    (tmp_path / "risk.paper.yaml").write_text(yaml.safe_dump(cfg))
    monkeypatch.setattr(limits_mod, "CONFIG_DIR", tmp_path)
    await seed_fresh(pool)
    v = await run_gate(pool, mk_intent())
    assert v.mode == "auto" and v.verdict == "pass"
    await approvals.create_pending(pool, v)
    assert await pool.fetchval("SELECT count(*) FROM approvals") == 0


async def test_decide_cannot_raise_limits_config_wins(pool):
    """Operator edit to a huge notional re-gates and stays rejected; the gate
    signature has no limits argument — no caller can override config."""
    import inspect

    assert "limits" not in inspect.signature(run_gate).parameters

    await seed_fresh(pool)
    run_id = await insert_run(pool, as_of=NOW, symbol="BTC", network=NET,
                              model_profile="test")
    intent = mk_intent(run_id=run_id, notional_usd=Decimal("500"))
    v = await run_gate(pool, intent)
    await approvals.create_pending(pool, v)
    # persist the intent artifact exactly as the pipeline does (watch-list #7)
    await insert_agent_output(pool, intent.run_id, role="trader", stage="intent",
                              model="test", content=intent.model_dump(), usage=Usage())
    res = await approvals.decide(pool, intent.intent_id, action="edit",
                                 notional=Decimal("999999"))
    assert res["verdict"]["verdict"] == "reject"
    assert any("max_order_notional_usd" in r for r in res["verdict"]["reasons"])
    # the original ticket is terminal (edited) and no new ticket was opened: a
    # rejected edit can never become an executable order
    assert res["new_ticket"] is False
    assert (await pool.fetchval("SELECT status FROM approvals WHERE intent_id=$1",
                               intent.intent_id)) == "edited"
    assert await pool.fetchval("SELECT count(*) FROM approvals") == 1


async def test_decide_accepts_approve_and_reject_once(pool):
    await seed_fresh(pool)
    for action in ("approve", "reject"):
        run_id = await insert_run(pool, as_of=NOW, symbol="BTC", network=NET,
                                  model_profile="test")
        intent = mk_intent(run_id=run_id)
        v = await run_gate(pool, intent)
        await approvals.create_pending(pool, v)
        await insert_agent_output(pool, intent.run_id, role="trader", stage="intent",
                                  model="test", content=intent.model_dump(), usage=Usage())
        res = await approvals.decide(pool, intent.intent_id, action=action)
        assert res["approval"]["status"] == {"approve": "approved",
                                             "reject": "rejected"}[action]
        with pytest.raises(approvals.ApprovalError):  # no double decide
            await approvals.decide(pool, intent.intent_id, action=action)
        assert await pool.fetchval(
            "SELECT count(*) FROM audit_log WHERE action=$1",
            f"approval_{action}") == 1


# --- audit covers every pass and every reject ---


async def test_every_pass_and_reject_is_audited_and_persisted(pool):
    await seed_fresh(pool)
    ok = await run_gate(pool, mk_intent())                     # pass
    bad = await run_gate(pool, mk_intent(notional_usd=Decimal("9")))  # reject
    assert await pool.fetchval("SELECT count(*) FROM gate_verdicts") == 2
    rows = await pool.fetch(
        "SELECT payload FROM audit_log WHERE action='gate' ORDER BY id")
    payloads = [json.loads(r["payload"]) for r in rows]
    assert [p["verdict"] for p in payloads] == ["pass", "reject"]
    assert payloads[1]["reasons"]
    assert (await pool.fetchrow(
        "SELECT verdict FROM gate_verdicts WHERE intent_id=$1",
        bad.intent_id))["verdict"] == "reject"
    assert (await pool.fetchrow(
        "SELECT verdict FROM gate_verdicts WHERE intent_id=$1",
        ok.intent_id))["verdict"] == "pass"


# --- config: source of limits, mainnet strictest ---


def test_mainnet_stricter_than_testnet_on_every_numeric_limit():
    m, t = load_limits("mainnet"), load_limits("testnet")
    for key in ("max_order_notional_usd", "max_position_per_symbol_usd",
                "max_total_exposure_usd", "max_leverage", "max_daily_loss_usd",
                "price_band_pct", "max_data_age_seconds"):
        assert getattr(m, key) < getattr(t, key), key
    assert m.locked and not t.locked
    assert m.require_stop_on_open and t.require_stop_on_open


def test_approval_is_the_default_mode_on_every_network():
    for net in ("paper", "testnet", "mainnet"):
        assert load_limits(net).mode == "approval"


# --- target-network marks: a testnet order is priced on the testnet market ---


async def test_gate_reads_target_network_mark(pool, monkeypatch):
    """A testnet limit priced off the TESTNET mark (120) passes; against the mainnet
    mark (100) the same limit would deviate 17% and be rejected. The verdict stores
    the mark it actually used."""
    monkeypatch.setattr(settings, "network", "testnet")
    await seed_fresh(pool, close="100")                  # mainnet mark + candle
    await seed_network_mark(pool, "testnet", mark="120")  # the testnet book
    intent = mk_intent(order_type="limit", limit_price=Decimal("117"),
                       stop_loss=Decimal("116"))
    v = await run_gate(pool, intent)
    assert v.verdict == "pass", [c.reason for c in v.checks if not c.ok]
    assert v.mark_price == Decimal("120")
    band = next(c for c in v.checks if c.name == "price_band")
    assert band.ok and band.observed.startswith("2.5")
    assert (await pool.fetchrow(
        "SELECT mark_price FROM gate_verdicts WHERE intent_id=$1",
        intent.intent_id))["mark_price"] == Decimal("120")


async def test_gate_no_mainnet_fallback(pool, monkeypatch):
    """No testnet mark -> the gate refuses on freshness. It never falls back to the
    mainnet mark (the divergence that fired a stop on placement live)."""
    monkeypatch.setattr(settings, "network", "testnet")
    await seed_fresh(pool, close="100")                  # mainnet rows only
    v = await run_gate(pool, mk_intent())
    assert v.verdict == "reject"
    assert "no stored market data" in reason_of(v, "data_freshness")
    assert v.mark_price is None and v.data_ts is None
    # a market order has no limit to band-check, so freshness is the only witness
    assert next(c for c in v.checks if c.name == "price_band").ok


async def test_freshness_uses_target_mark_ts_only(pool, monkeypatch):
    """A 3h-old testnet mark is stale even next to a fresh mainnet candle: `data_ts`
    is the mark's own timestamp, never max()ed with the candle."""
    monkeypatch.setattr(settings, "network", "testnet")
    stale = datetime.now(tz=UTC) - timedelta(hours=3)
    await store.insert_candles(
        pool, [(V, "BTC", "1h", datetime.now(tz=UTC), "99", "101", "98", "100", "10")])
    await seed_network_mark(pool, "testnet", at=stale, mark="100")
    v = await run_gate(pool, mk_intent())
    assert v.verdict == "reject"
    assert "exceeds max_data_age_seconds" in reason_of(v, "data_freshness")
    assert v.data_ts == stale


async def test_stop_side_exactly_at_mark_rejected(pool):
    """Shared comparator: a stop AT the reference is already on the wrong side — it
    fires on the next tick. The gate and the executor agree on this boundary."""
    await seed_fresh(pool)                               # paper mark 100
    v = await run_gate(pool, mk_intent(stop_loss=Decimal("100")))
    assert v.verdict == "reject"
    assert "stop_side" in reason_of(v, "stop_side")


async def test_reduce_only_skips_stop_side(pool):
    """A reduce-only order carries no protective stop, so its stop_loss is inert."""
    await seed_fresh(pool)
    await seed_position(pool, size="5", mark="100")
    v = await run_gate(pool, mk_intent(side="sell", reduce_only=True,
                                       stop_loss=Decimal("110")))
    assert next(c for c in v.checks if c.name == "stop_side").ok


# --- pipeline wiring: the runner gates after the PM, and only the runner ---


async def _seed_run_market(pool, as_of, hours=6):
    await store.insert_candles(pool, [
        (V, "BTC", "1h", as_of - timedelta(hours=h), "99", "102", "98", "100", "10")
        for h in range(hours, -1, -1)])
    await store.insert_funding(pool, [
        (V, "BTC", as_of - timedelta(hours=h), "0.00001", None)
        for h in range(hours, -1, -1)])


async def test_fake_run_gates_intent_and_opens_pending_approval(pool):
    as_of = hour_trunc(datetime.now(tz=UTC))
    await _seed_run_market(pool, as_of)
    providers = ProviderSet({"free": FakeProvider(), "paid": FakeProvider("fake-paid")})
    outcome = await run_one(pool, "BTC", as_of, "free", providers, Budget(),
                           {"profiles": {}})
    assert outcome.status == "completed" and outcome.intent_id
    assert outcome.gate_verdict == "pass"
    v = await pool.fetchrow(
        "SELECT verdict, network, mode FROM gate_verdicts WHERE intent_id=$1",
        outcome.intent_id)
    assert v["verdict"] == "pass" and v["network"] == NET and v["mode"] == "approval"
    checks = json.loads((await pool.fetchrow(
        "SELECT checks FROM gate_verdicts WHERE intent_id=$1",
        outcome.intent_id))["checks"])
    assert len(checks) == len(CHECK_NAMES) and all(c["ok"] for c in checks)
    assert (await pool.fetchrow(
        "SELECT status FROM approvals WHERE intent_id=$1",
        outcome.intent_id))["status"] == "pending"


async def test_fake_run_pm_reject_gates_for_record_but_no_ticket(pool):
    as_of = hour_trunc(datetime.now(tz=UTC))
    await _seed_run_market(pool, as_of)
    providers = ProviderSet({"free": FakeProvider(judge_no_view=True),
                             "paid": FakeProvider("fake-paid")})
    outcome = await run_one(pool, "BTC", as_of, "free", providers, Budget(),
                           {"profiles": {}})
    assert outcome.status == "completed" and outcome.pm_action == "reject"
    # verdict exists for the record; no approval ticket is opened
    assert await pool.fetchval("SELECT count(*) FROM gate_verdicts") == 1
    assert await pool.fetchval("SELECT count(*) FROM approvals") == 0


def test_no_agent_stage_can_call_the_gate():
    """Structural invariant: the graph never imports the risk gate; only the
    runner gates, after the PM."""
    import inspect

    import app.agents.graph as graph_mod

    assert "app.risk" not in inspect.getsource(graph_mod)
