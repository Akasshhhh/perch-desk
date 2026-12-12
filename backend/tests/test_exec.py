"""C4 execution tests — offline, DB-backed, no network, no venue order.

Proves each blocker the audit named:
B1 atomic double-approve -> one order; B2 network mismatch refused; B3 re-gate
after a kill engage blocks; B4 edited ticket re-gates + new pending; B5 cloid
retry yields one venue order; B6 auto mode respects a PM reject; B7 every
transition (and the illegal ones); B8 partial fill updates positions in the same
tx; B9 paper fills on the gate's mark timestamp; B10 schema columns; B11 mainnet
lock with ZERO keys (venue construction is a spy that would fail); B12 kill
cancel pass; B13 min notional AFTER the size floor.
"""
import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest

from app.agents.persist import insert_agent_output, insert_decision, insert_run
from app.agents.providers import Usage
from app.config import settings
from app.contracts import GateMode, OrderIntent
from app.exec import orders as om
from app.exec import reconcile as rec
from app.exec import runner as exec_runner
from app.exec import venue as venue_mod
from app.exec.hyperliquid import RoundError, check_min_notional, round_price, round_size
from app.exec.runner import execute_approved
from app.exec.venue import PaperVenue, VenueAck, VenueError, VenueOrder
from app.market import store
from app.risk import approvals, kill, unlock
from app.risk.gate import gate

V = settings.venue
NET = settings.network  # paper in tests


def mk_intent(**over) -> OrderIntent:
    base = dict(
        intent_id=uuid4(), run_id=uuid4(), as_of=datetime.now(tz=UTC), symbol="BTC",
        side="buy", notional_usd=Decimal("500"), order_type="market", limit_price=None,
        leverage=Decimal("2"), stop_loss=Decimal("98"), take_profit=Decimal("106"),
        reduce_only=False, time_in_force="Gtc", thesis="offline bull thesis text",
        invalidation="close below the stop ends the thesis")
    base.update(over)
    return OrderIntent(**base)


async def seed_market(pool, symbol="BTC", at=None, price="100"):
    at = at or datetime.now(tz=UTC)
    await store.insert_candles(pool, [(V, symbol, "1h", at, "99", "101", "98", price, "10")])
    await store.insert_marks(pool, [(V, symbol, at, price, None)])
    return at


async def seed_run(pool, *, symbol="BTC", notional="500", pm="approve",
                   network=NET, with_ticket=True, approved=True,
                   at=None) -> tuple[UUID, OrderIntent]:
    """A run + intent + PM decision, mirrored from the pipeline's persistence.

    `approved=False` leaves the ticket pending for approval-flow tests; the default
    approves it the way an operator would, so the executor can claim it.
    """
    at = await seed_market(pool, symbol, at)
    run_id = await insert_run(pool, as_of=at, symbol=symbol, network=network,
                              model_profile="test")
    intent = mk_intent(run_id=run_id, as_of=at, symbol=symbol,
                       notional_usd=Decimal(notional))
    await insert_agent_output(pool, run_id, role="trader", stage="intent", model="test",
                              content=intent.model_dump(), usage=Usage())
    await insert_decision(pool, run_id, intent_id=intent.intent_id,
                          approved=pm != "reject", action=pm,
                          final_notional=Decimal(notional), reasons=["test decision"])
    if with_ticket:
        verdict = await gate(pool, intent)
        assert verdict.verdict == "pass", [c.reason for c in verdict.checks if not c.ok]
        await approvals.create_pending(pool, verdict)
        if approved:
            await approvals.decide(pool, intent.intent_id, action="approve")
    return run_id, intent


class FakeVenue:
    """Deterministic venue double. Records every submit so tests can count them."""

    network = "testnet"

    def __init__(self, *, sz_decimals: int = 5, ack: str = "fill",
                 timeout: bool = False, venue_has_order: bool = False,
                 open_orders: list | None = None):
        self.sz = sz_decimals
        self.ack = ack
        self.timeout = timeout
        self.venue_has_order = venue_has_order
        self.submits: list[VenueOrder] = []
        self.cancelled: list[str] = []
        self._open = open_orders or []

    async def sz_decimals(self, symbol: str) -> int:
        return self.sz

    async def submit(self, order: VenueOrder) -> VenueAck:
        if self.timeout:
            raise TimeoutError("simulated submit timeout")
        self.submits.append(order)
        if self.ack == "reject":
            return VenueAck(accepted=False, ack_ts=datetime.now(tz=UTC),
                            reject_reason="insufficient margin")
        if self.ack == "rest":
            return VenueAck(accepted=True, ack_ts=datetime.now(tz=UTC), resting=True,
                            venue_oid="9001")
        size = order.size if self.ack == "fill" else order.size / 2
        return VenueAck(accepted=True, ack_ts=datetime.now(tz=UTC), venue_oid="9001",
                        filled_size=size, avg_price=Decimal("100"),
                        fee_usd=Decimal("0.35"), venue_fill_id=f"{order.cloid}:0")

    async def cancel(self, cloid: str) -> bool:
        self.cancelled.append(cloid)
        return True

    async def open_orders(self) -> list[dict]:
        return self._open

    async def positions(self) -> list[dict]:
        return []

    async def account(self) -> dict:
        return {"network": self.network}

    async def order_status_by_cloid(self, cloid: str) -> dict | None:
        if self.venue_has_order:
            return {"status": "order", "order": {"status": "open", "oid": "9001"}}
        return None

    async def aclose(self) -> None:
        return None


# --- B1: exactly one caller wins the claim; exactly one order exists ----------


async def test_double_approve_produces_exactly_one_order(pool):
    _run_id, intent = await seed_run(pool)
    res = await asyncio.gather(
        execute_approved(pool, intent.intent_id),
        execute_approved(pool, intent.intent_id),
        execute_approved(pool, intent.intent_id),
    )
    statuses = sorted(r.status for r in res)
    assert statuses == ["executed", "noop", "noop"], statuses
    assert await pool.fetchval(
        "SELECT count(*) FROM orders WHERE order_role='entry'") == 1
    assert await pool.fetchval(
        "SELECT count(*) FROM orders WHERE intent_id=$1 AND order_role='entry'",
        intent.intent_id) == 1
    assert (await pool.fetchval("SELECT status FROM approvals WHERE intent_id=$1",
                               intent.intent_id)) == "approved"


async def test_approval_claim_is_a_single_conditional_update(pool):
    """One winner per approved ticket; a pending ticket is not claimable at all."""
    _run_id, pending = await seed_run(pool, approved=False)
    assert await approvals.claim(pool, pending.intent_id, pending.run_id,
                                 mode=GateMode.APPROVAL) is None
    await approvals.decide(pool, pending.intent_id, action="approve")
    first = await approvals.claim(pool, pending.intent_id, pending.run_id,
                                  mode=GateMode.APPROVAL)
    second = await approvals.claim(pool, pending.intent_id, pending.run_id,
                                   mode=GateMode.APPROVAL)
    assert first is not None and second is None


# --- B3: an approval is not a licence — re-gate happens right before submit --


async def test_regate_blocks_when_kill_engaged_after_approval(pool):
    _run_id, intent = await seed_run(pool)
    await kill.engage(pool, NET, actor="operator", reason="flash crash")
    res = await execute_approved(pool, intent.intent_id)
    assert res.status == "refused"
    assert "regate_reject" in res.reason and "kill_switch" in res.reason
    assert await pool.fetchval("SELECT count(*) FROM orders") == 0
    # the refusal is audited and the fresh verdict is on record as a reject
    assert await pool.fetchval(
        "SELECT count(*) FROM audit_log WHERE action='exec_refused'") == 1
    assert await pool.fetchval(
        "SELECT verdict FROM gate_verdicts ORDER BY created_at DESC LIMIT 1") == "reject"


async def test_regate_blocks_when_market_data_went_stale(pool):
    """The gate is re-run on the intent's as_of: a stale mark rejects at submit."""
    old = datetime.now(tz=UTC) - timedelta(hours=4)  # paper max_data_age 7200s
    _run_id, intent = await seed_run(pool, at=old, with_ticket=False)
    await pool.execute(
        "INSERT INTO approvals (intent_id, run_id, status) VALUES ($1,$2,'approved')",
        intent.intent_id, intent.run_id)
    res = await execute_approved(pool, intent.intent_id)
    assert res.status == "refused" and "data_freshness" in res.reason
    assert await pool.fetchval("SELECT count(*) FROM orders") == 0


# --- B2: network identity is checked, never assumed --------------------------


async def test_network_mismatch_between_run_and_active_network_is_refused(pool):
    _run_id, intent = await seed_run(pool, network="testnet", with_ticket=False)
    await pool.execute(
        "INSERT INTO approvals (intent_id, run_id, status) VALUES ($1,$2,'approved')",
        intent.intent_id, intent.run_id)
    res = await execute_approved(pool, intent.intent_id)
    assert res.status == "refused" and "network mismatch" in res.reason
    assert await pool.fetchval("SELECT count(*) FROM orders") == 0


# --- B6: auto mode still refuses a PM reject --------------------------------


async def test_pm_reject_never_executes_even_in_auto_mode(pool, monkeypatch, tmp_path):
    import yaml

    from app.risk import limits as limits_mod

    cfg = yaml.safe_load((limits_mod.CONFIG_DIR / "risk.paper.yaml").read_text())
    cfg["mode"] = "auto"
    (tmp_path / "risk.paper.yaml").write_text(yaml.safe_dump(cfg))
    monkeypatch.setattr(limits_mod, "CONFIG_DIR", tmp_path)

    _run_id, intent = await seed_run(pool, pm="reject", with_ticket=False)
    res = await execute_approved(pool, intent.intent_id)
    assert res.status == "refused" and "pm_reject" in res.reason
    assert await pool.fetchval("SELECT count(*) FROM orders") == 0


async def test_auto_mode_claims_without_a_ticket_and_executes(pool, monkeypatch, tmp_path):
    import yaml

    from app.risk import limits as limits_mod

    cfg = yaml.safe_load((limits_mod.CONFIG_DIR / "risk.paper.yaml").read_text())
    cfg["mode"] = "auto"
    (tmp_path / "risk.paper.yaml").write_text(yaml.safe_dump(cfg))
    monkeypatch.setattr(limits_mod, "CONFIG_DIR", tmp_path)

    _run_id, intent = await seed_run(pool, with_ticket=False)
    res = await execute_approved(pool, intent.intent_id)
    assert res.status == "executed" and res.state == "filled"
    assert await pool.fetchval(
        "SELECT decided_by FROM approvals WHERE intent_id=$1", intent.intent_id) == "executor"


# --- B4: edited tickets are terminal; the edit re-gates and re-tickets -------


async def test_edit_re_gates_and_opens_a_new_pending_ticket(pool):
    run_id, intent = await seed_run(pool, notional="500", approved=False)
    res = await approvals.decide(pool, intent.intent_id, action="edit",
                                 notional=Decimal("300"))
    assert res["new_ticket"] is True and res["verdict"]["verdict"] == "pass"
    assert (await pool.fetchval("SELECT status FROM approvals WHERE intent_id=$1",
                               intent.intent_id)) == "edited"
    new_id = UUID(res["intent_id"])
    assert new_id != intent.intent_id
    assert (await pool.fetchval("SELECT status FROM approvals WHERE intent_id=$1",
                                new_id)) == "pending"
    # a pending ticket cannot be executed (the executor never self-approves)
    early = await execute_approved(pool, new_id)
    assert early.status == "refused" and "ticket_not_approved" in early.reason

    await approvals.decide(pool, new_id, action="approve")
    # executing the EDIT uses the edited notional, not the original 500
    out = await execute_approved(pool, new_id)
    assert out.status == "executed"
    size = await pool.fetchval("SELECT size FROM orders WHERE intent_id=$1", new_id)
    assert Decimal(size) == Decimal("3")  # 300 / mark 100, BTC szDecimals 5
    # the edited-out original cannot be executed
    old = await execute_approved(pool, intent.intent_id)
    assert old.status == "refused" and "ticket is edited" in old.reason
    assert await pool.fetchval("SELECT count(*) FROM orders WHERE intent_id=$1",
                               intent.intent_id) == 0
    # the operator edit is its own artifact and won the "authoritative intent" read
    assert await pool.fetchval(
        """SELECT count(*) FROM agent_outputs WHERE run_id=$1 AND stage='intent_edited'""",
        run_id) == 1


async def test_pm_resize_is_what_the_executor_sizes_from(pool):
    """load_intent folds intent + intent_resized: the PM's size wins."""
    at = await seed_market(pool)
    run_id = await insert_run(pool, as_of=at, symbol="BTC", network=NET,
                              model_profile="test")
    intent = mk_intent(run_id=run_id, as_of=at, notional_usd=Decimal("500"))
    await insert_agent_output(pool, run_id, role="trader", stage="intent", model="test",
                              content=intent.model_dump(), usage=Usage())
    await insert_agent_output(pool, run_id, role="pm", stage="intent_resized",
                              model="test",
                              content={"intent_id": str(intent.intent_id),
                                       "final_notional_usd": "200"}, usage=Usage())
    await insert_decision(pool, run_id, intent_id=intent.intent_id, approved=True,
                          action="resize", final_notional=Decimal("200"), reasons=["x"])
    v = await gate(pool, intent)
    await approvals.create_pending(pool, v)
    await approvals.decide(pool, intent.intent_id, action="approve")
    out = await execute_approved(pool, intent.intent_id)
    assert out.status == "executed"
    assert Decimal(await pool.fetchval("SELECT size FROM orders WHERE intent_id=$1",
                                       intent.intent_id)) == Decimal("2")  # 200 / 100


# --- B5: a timeout is never a second order ----------------------------------


async def test_submit_timeout_with_venue_order_recovers_by_cloid_single_order(pool):
    _run_id, intent = await seed_run(pool, with_ticket=False)
    await pool.execute(
        "INSERT INTO approvals (intent_id, run_id, status) VALUES ($1,$2,'approved')",
        intent.intent_id, intent.run_id)
    fake = FakeVenue(timeout=True, venue_has_order=True)
    res = await execute_approved(pool, intent.intent_id, venue=fake)
    assert res.status == "executed" and res.state == "acknowledged"
    assert res.reason and "cloid" in res.reason
    assert await pool.fetchval("SELECT count(*) FROM orders") == 1
    assert len(fake.submits) == 0                      # nothing was really submitted
    assert await pool.fetchval(
        "SELECT count(*) FROM audit_log WHERE action='exec_recovered'") == 1


async def test_submit_timeout_without_venue_order_expires_and_never_retries(pool):
    _run_id, intent = await seed_run(pool, with_ticket=False)
    await pool.execute(
        "INSERT INTO approvals (intent_id, run_id, status) VALUES ($1,$2,'approved')",
        intent.intent_id, intent.run_id)
    res = await execute_approved(pool, intent.intent_id, venue=FakeVenue(timeout=True))
    assert res.status == "refused" and res.state == "expired"
    assert await pool.fetchval("SELECT count(*) FROM orders") == 1
    # a retry of the same intent cannot create a second live entry
    again = await execute_approved(pool, intent.intent_id)
    assert again.status == "noop"


def test_cloid_is_stable_and_attempt_scoped():
    intent_id = uuid4()
    a = om.derive_cloid(intent_id, "entry", 0)
    assert a == om.derive_cloid(intent_id, "entry", 0)
    assert a.startswith("0x") and len(a) == 34
    assert a != om.derive_cloid(intent_id, "entry", 1)
    assert a != om.derive_cloid(intent_id, "stop", 0)


# --- B7: state machine, all legal moves and the illegal ones ----------------


async def _new_order(pool, *, role="entry", status="intent") -> UUID:
    _run_id, intent = await seed_run(pool)
    async with pool.acquire() as conn:
        return await conn.fetchval(
            """INSERT INTO orders (intent_id, network, venue, symbol, side, order_type,
                                   tif, size, price, cloid, state, order_role)
               VALUES ($1,$2,'hyperliquid','BTC','buy','market','Gtc',1,100,$3,$4,$5)
               RETURNING id""",
            intent.intent_id, NET, om.derive_cloid(intent.intent_id, role),
            status, role)


async def test_every_legal_transition_persists_an_event(pool):
    path = ["intent", "checked", "submitted", "acknowledged", "partially_filled",
            "cancelled"]
    order_id = await _new_order(pool)
    for frm, to in zip(path, path[1:], strict=False):
        row = await om.transition(pool, order_id, to, reason=f"to {to}")
        assert row["from_state"] == frm and row["to_state"] == to
    events = await pool.fetch(
        "SELECT from_state, to_state FROM order_events WHERE order_id=$1 ORDER BY id",
        order_id)
    assert [(e["from_state"], e["to_state"]) for e in events] == list(
        zip(path, path[1:], strict=False))
    assert (await pool.fetchval("SELECT state FROM orders WHERE id=$1", order_id)) == \
        "cancelled"


async def test_b7_terminal_paths_are_reachable(pool):
    # submitted -> expired (submit timeout)
    o1 = await _new_order(pool, status="submitted")
    assert (await om.transition(pool, o1, "expired", reason="timeout"))["to_state"] == "expired"
    # acknowledged -> cancelled
    o2 = await _new_order(pool, status="acknowledged")
    assert (await om.transition(pool, o2, "cancelled", reason="kill"))["to_state"] == \
        "cancelled"
    # acknowledged -> expired
    o3 = await _new_order(pool, status="acknowledged")
    assert (await om.transition(pool, o3, "expired", reason="tif"))["to_state"] == "expired"
    # partially_filled -> cancelled and -> rejected
    o4 = await _new_order(pool, status="partially_filled")
    assert (await om.transition(pool, o4, "cancelled", reason="kill"))["to_state"] == \
        "cancelled"
    o5 = await _new_order(pool, status="partially_filled")
    assert (await om.transition(pool, o5, "rejected", reason="venue"))["to_state"] == \
        "rejected"


async def test_illegal_transitions_raise_and_write_no_event(pool):
    order_id = await _new_order(pool, status="intent")
    with pytest.raises(om.IllegalTransition):
        await om.transition(pool, order_id, "filled", reason="skip ahead")
    with pytest.raises(om.IllegalTransition):
        await om.transition(pool, order_id, "acknowledged", reason="skip ack")
    assert (await pool.fetchval("SELECT state FROM orders WHERE id=$1", order_id)) == "intent"
    # terminal is terminal
    await om.transition(pool, order_id, "rejected", reason="nope")
    with pytest.raises(om.IllegalTransition):
        await om.transition(pool, order_id, "checked", reason="revive")
    assert await pool.fetchval(
        "SELECT count(*) FROM order_events WHERE order_id=$1 AND to_state='filled'",
        order_id) == 0


async def test_order_events_is_append_only(pool):
    import asyncpg

    order_id = await _new_order(pool)
    await om.transition(pool, order_id, "checked", reason="ok")
    event_id = await pool.fetchval("SELECT max(id) FROM order_events WHERE order_id=$1",
                                   order_id)
    with pytest.raises(asyncpg.PostgresError):
        await pool.execute("UPDATE order_events SET to_state='filled' WHERE id=$1", event_id)
    with pytest.raises(asyncpg.PostgresError):
        await pool.execute("DELETE FROM order_events WHERE id=$1", event_id)


def test_ioc_and_alo_map_to_terminal_states():
    unfilled = VenueAck(accepted=True, ack_ts=datetime.now(tz=UTC), resting=False)
    assert om.next_state_for_ack(unfilled, tif="Ioc", size=Decimal(1)) == \
        ("expired", "ioc_unfilled")
    assert om.next_state_for_ack(unfilled, tif="Alo", size=Decimal(1)) == \
        ("rejected", "alo_would_cross_or_no_fill")
    rest = VenueAck(accepted=True, ack_ts=datetime.now(tz=UTC), resting=True)
    assert om.next_state_for_ack(rest, tif="Gtc", size=Decimal(1)) == ("acknowledged", None)
    half = VenueAck(accepted=True, ack_ts=datetime.now(tz=UTC),
                    filled_size=Decimal("0.4"), avg_price=Decimal(100))
    assert om.next_state_for_ack(half, tif="Gtc", size=Decimal(1)) == \
        ("partially_filled", None)
    full = VenueAck(accepted=True, ack_ts=datetime.now(tz=UTC),
                    filled_size=Decimal(1), avg_price=Decimal(100))
    assert om.next_state_for_ack(full, tif="Ioc", size=Decimal(1)) == ("filled", None)


# --- B8: the fill and the position move in the same transaction -------------


async def test_partial_fill_updates_positions_in_the_same_transaction(pool):
    _run_id, intent = await seed_run(pool, with_ticket=False, notional="500")
    await pool.execute(
        "INSERT INTO approvals (intent_id, run_id, status) VALUES ($1,$2,'approved')",
        intent.intent_id, intent.run_id)
    fake = FakeVenue(ack="half")   # fills half the size
    res = await execute_approved(pool, intent.intent_id, venue=fake)
    assert res.status == "executed" and res.state == "partially_filled"
    filled = Decimal(await pool.fetchval("SELECT filled_size FROM orders WHERE id=$1",
                                         res.order_id))
    pos = await pool.fetchrow("SELECT size, entry_price FROM positions WHERE network=$1 "
                              "AND symbol='BTC'", NET)
    assert pos is not None and Decimal(pos["size"]) == filled
    assert await pool.fetchval("SELECT count(*) FROM fills WHERE order_id=$1",
                               res.order_id) == 1


async def test_position_math_averages_entry_and_flips_through_zero(pool):
    order_id = await _new_order(pool)
    async with pool.acquire() as conn:
        await om.apply_fill(conn, order_id=order_id, network=NET, symbol="BTC", side="buy",
                            price=Decimal("100"), size=Decimal("1"), fee_usd=Decimal(0),
                            venue_fill_id="t1")
    async with pool.acquire() as conn:
        await om.apply_fill(conn, order_id=order_id, network=NET, symbol="BTC", side="buy",
                            price=Decimal("110"), size=Decimal("1"), fee_usd=Decimal(0),
                            venue_fill_id="t2")
    row = await pool.fetchrow("SELECT size, entry_price FROM positions WHERE symbol='BTC'")
    assert Decimal(row["size"]) == 2 and Decimal(row["entry_price"]) == Decimal("105")
    async with pool.acquire() as conn:  # sell 3: flips to short 1 at 120
        await om.apply_fill(conn, order_id=order_id, network=NET, symbol="BTC", side="sell",
                            price=Decimal("120"), size=Decimal("3"), fee_usd=Decimal(0),
                            venue_fill_id="t3")
    row = await pool.fetchrow("SELECT size, entry_price FROM positions WHERE symbol='BTC'")
    assert Decimal(row["size"]) == -1 and Decimal(row["entry_price"]) == Decimal("120")


async def test_duplicate_venue_fill_id_is_idempotent(pool):
    _run_id, intent = await seed_run(pool)
    res = await execute_approved(pool, intent.intent_id)
    first = await pool.fetchval("SELECT filled_size FROM orders WHERE id=$1", res.order_id)
    async with pool.acquire() as conn:
        again = await om.apply_fill(conn, order_id=res.order_id, network=NET, symbol="BTC",
                                    side="buy", price=Decimal("100.05"),
                                    size=Decimal("5"), fee_usd=Decimal("0.35"),
                                    venue_fill_id=f"{om.derive_cloid(intent.intent_id)}:0")
    assert again is False
    assert Decimal(await pool.fetchval("SELECT filled_size FROM orders WHERE id=$1",
                                       res.order_id)) == Decimal(first)


# --- B9: paper fills on the mark the gate evaluated, not "latest" -----------


async def test_paper_fill_uses_the_gate_mark_timestamp(pool):
    _run_id, intent = await seed_run(pool, notional="500")
    # a LATER, very different mark appears before submit — it must be ignored
    later = datetime.now(tz=UTC) + timedelta(minutes=1)
    await store.insert_marks(pool, [(V, "BTC", later, "900", None)])

    res = await execute_approved(pool, intent.intent_id)
    assert res.status == "executed" and res.state == "filled"
    # gate mark 100 (+5bps = 100.05) rounds to BTC's tick (szDecimals 5 -> 1 decimal)
    assert Decimal(res.avg_price) == Decimal("100.0")   # a "latest mark" read would be 900
    order = await pool.fetchrow("SELECT mark_ts, price, size FROM orders WHERE id=$1",
                                res.order_id)
    verdict_ts = await pool.fetchval(
        "SELECT data_ts FROM gate_verdicts ORDER BY created_at DESC LIMIT 1")
    assert order["mark_ts"] == verdict_ts
    assert Decimal(order["size"]) == Decimal("5")


async def test_paper_fee_and_slippage_are_deterministic_bps(pool):
    now = datetime.now(tz=UTC)
    v = PaperVenue({"ETH": (Decimal("3000"), now)})
    ack = await v.submit(VenueOrder(network="paper", symbol="ETH", side="buy",
                                    size=Decimal("1"), price=Decimal("3150"),
                                    order_type="market", cloid="0xabc"))
    assert ack.avg_price == Decimal("3001.5")           # +5 bps
    assert ack.fee_usd == Decimal("3001.5") * Decimal("7") / Decimal(10000)
    short = await v.submit(VenueOrder(network="paper", symbol="ETH", side="sell",
                                      size=Decimal("1"), price=Decimal("2850"),
                                      order_type="market", cloid="0xdef"))
    assert short.avg_price == Decimal("2998.5")         # -5 bps


async def test_paper_refuses_to_fill_without_a_gate_mark(pool):
    v = PaperVenue({})
    ack = await v.submit(VenueOrder(network="paper", symbol="BTC", side="buy",
                                    size=Decimal("5"), price=Decimal("100"),
                                    order_type="market", cloid="0x0"))
    assert ack.accepted is False and "no gate mark" in (ack.reject_reason or "")


# --- e2e: the whole chain, shown as an event trail --------------------------


async def test_paper_e2e_event_chain_fill_position_latency(pool):
    run_id, intent = await seed_run(pool, notional="500")
    res = await execute_approved(pool, intent.intent_id)
    assert res.status == "executed"

    chain = await pool.fetch(
        """SELECT from_state, to_state, reason FROM order_events
            WHERE order_id=$1 ORDER BY id""", res.order_id)
    moves = [(e["from_state"], e["to_state"]) for e in chain]
    assert moves[0] == (None, "intent")
    assert moves[1:] == [("intent", "checked"), ("checked", "submitted"),
                         ("submitted", "filled")]

    # protective stop rests as a reduce-only child order
    stop = await pool.fetchrow(
        """SELECT side, reduce_only, stop_price, parent_order_id, state, order_role
             FROM orders WHERE intent_id=$1 AND order_role='stop'""", intent.intent_id)
    assert stop is not None and stop["side"] == "sell" and stop["reduce_only"] is True
    assert stop["state"] == "acknowledged" and stop["parent_order_id"] == res.order_id
    assert res.stop_order_id is not None

    fill = await pool.fetchrow("SELECT price, size, fee_usd FROM fills WHERE order_id=$1",
                               res.order_id)
    assert Decimal(fill["price"]) == Decimal("100.0")   # BTC tick: 5bps is below 0.1
    assert Decimal(fill["fee_usd"]) == Decimal("0.35")  # 500 * 7bps
    pos = await pool.fetchrow("SELECT size FROM positions WHERE network=$1 AND symbol='BTC'",
                              NET)
    assert Decimal(pos["size"]) == Decimal("5")

    lat = await pool.fetchrow("SELECT market_data_ts, ack_ts, latency_ms "
                              "FROM latency_samples WHERE order_id=$1", res.order_id)
    assert lat is not None and lat["latency_ms"] >= 0
    assert lat["ack_ts"] >= lat["market_data_ts"]
    assert await pool.fetchval("SELECT latency_ms FROM orders WHERE id=$1",
                               res.order_id) == lat["latency_ms"]
    # the order references the verdict that authorised it
    assert (await pool.fetchrow("SELECT gate_verdict_id, mark_ts, attempt FROM orders "
                               "WHERE id=$1", res.order_id))["gate_verdict_id"] is not None
    assert await pool.fetchval(
        "SELECT count(*) FROM audit_log WHERE action='order_ack' AND run_id=$1",
        run_id) == 1


async def test_reject_from_venue_marks_the_order_rejected(pool):
    _run_id, intent = await seed_run(pool, with_ticket=False)
    await pool.execute(
        "INSERT INTO approvals (intent_id, run_id, status) VALUES ($1,$2,'approved')",
        intent.intent_id, intent.run_id)
    res = await execute_approved(pool, intent.intent_id, venue=FakeVenue(ack="reject"))
    assert res.status == "refused" and res.state == "rejected"
    assert await pool.fetchval("SELECT reject_reason FROM orders WHERE id=$1",
                               res.order_id) == "insufficient margin"
    assert await pool.fetchval("SELECT count(*) FROM positions") == 0


# --- B10: the schema the contract promised ---------------------------------


async def test_orders_table_carries_the_c4_columns(pool):
    cols = {r["column_name"] for r in await pool.fetch(
        "SELECT column_name FROM information_schema.columns WHERE table_name='orders'")}
    for c in ("gate_verdict_id", "mark_ts", "order_role", "parent_order_id",
              "filled_size", "avg_fill_price", "attempt", "cloid", "latency_ms"):
        assert c in cols, c
    vcols = {r["column_name"] for r in await pool.fetch(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_name='gate_verdicts'")}
    assert {"mark_price", "data_ts"} <= vcols


async def test_one_live_entry_per_intent_is_enforced_by_the_database(pool):
    import asyncpg

    _run_id, intent = await seed_run(pool)
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO orders (intent_id, network, venue, symbol, side, order_type,
                                   tif, size, cloid, state, order_role)
               VALUES ($1,$2,'hyperliquid','BTC','buy','market','Gtc',1,'0xa','acknowledged',
                       'entry')""", intent.intent_id, NET)
        with pytest.raises(asyncpg.UniqueViolationError):
            await conn.execute(
                """INSERT INTO orders (intent_id, network, venue, symbol, side, order_type,
                                       tif, size, cloid, state, order_role)
                   VALUES ($1,$2,'hyperliquid','BTC','buy','market','Gtc',1,'0xb',
                           'submitted','entry')""", intent.intent_id, NET)
    # a terminal entry frees the slot
    async with pool.acquire() as conn:
        await conn.execute("UPDATE orders SET state='cancelled' WHERE cloid='0xa'")
        await conn.execute(
            """INSERT INTO orders (intent_id, network, venue, symbol, side, order_type,
                                   tif, size, cloid, state, order_role)
               VALUES ($1,$2,'hyperliquid','BTC','buy','market','Gtc',1,'0xb','submitted',
                       'entry')""", intent.intent_id, NET)


# --- B11: mainnet locked with ZERO keys; the venue is never even built ------


async def _seed_mainnet_ticket(pool) -> OrderIntent:
    """A mainnet run + pending ticket as if it had been approved before a lock."""
    at = await seed_market(pool)  # market data is public mainnet data in every mode
    run_id = await insert_run(pool, as_of=at, symbol="BTC", network="mainnet",
                              model_profile="test")
    intent = mk_intent(run_id=run_id, as_of=at)
    await insert_agent_output(pool, run_id, role="trader", stage="intent", model="test",
                              content=intent.model_dump(), usage=Usage())
    await insert_decision(pool, run_id, intent_id=intent.intent_id, approved=True,
                          action="approve", final_notional=Decimal("500"), reasons=["x"])
    await pool.execute(
        "INSERT INTO approvals (intent_id, run_id, status) VALUES ($1,$2,'approved')",
        intent.intent_id, run_id)
    return intent


async def test_mainnet_locked_with_zero_keys_never_builds_a_venue(pool, monkeypatch):
    monkeypatch.setattr(settings, "network", "mainnet")
    monkeypatch.delenv("HL_MAINNET_API_WALLET_KEY", raising=False)
    monkeypatch.delenv("HL_MAINNET_ACCOUNT_ADDRESS", raising=False)
    built: list[str] = []

    def spy(network: str, *, read_only: bool = True):
        built.append(network)
        raise AssertionError("venue must not be constructed while mainnet is locked")

    monkeypatch.setattr(venue_mod, "_make_hl_venue", spy)
    intent = await _seed_mainnet_ticket(pool)

    res = await execute_approved(pool, intent.intent_id)
    assert res.status == "refused"
    assert "network_locked" in res.reason and "mainnet" in res.reason
    assert built == []                                   # transport never even built
    assert await pool.fetchval("SELECT count(*) FROM orders") == 0
    with pytest.raises(VenueError):
        venue_mod.load_credentials("mainnet")


async def test_mainnet_unlock_then_missing_key_refuses_without_a_transport(pool,
                                                                          monkeypatch):
    monkeypatch.setattr(settings, "network", "mainnet")
    monkeypatch.delenv("HL_MAINNET_API_WALLET_KEY", raising=False)
    monkeypatch.delenv("HL_MAINNET_ACCOUNT_ADDRESS", raising=False)
    intent = await _seed_mainnet_ticket(pool)
    await unlock.unlock(pool, "mainnet", actor="operator", confirm="UNLOCK MAINNET")

    # the unlock clears gate check 2 ...
    v = await gate(pool, intent)
    assert next(c.ok for c in v.checks if c.name == "network_locked") is True
    # ... but with no key the executor refuses before building anything
    res = await execute_approved(pool, intent.intent_id)
    assert res.status == "refused" and "venue_unavailable" in res.reason
    assert await pool.fetchval("SELECT count(*) FROM orders") == 0
    assert await pool.fetchval("SELECT count(*) FROM audit_log WHERE action='unlock'") == 1


async def test_unlock_expiry_re_locks_the_gate(pool, monkeypatch):
    monkeypatch.setattr(settings, "network", "mainnet")
    intent = await _seed_mainnet_ticket(pool)
    await unlock.unlock(pool, "mainnet", actor="operator", confirm="UNLOCK MAINNET",
                        ttl_min=-1)  # already expired
    v = await gate(pool, intent)
    reason = next(c.reason for c in v.checks if c.name == "network_locked")
    assert "locked" in reason


async def test_unlock_requires_the_exact_confirm_phrase(pool):
    with pytest.raises(unlock.UnlockError):
        await unlock.unlock(pool, "mainnet", actor="operator", confirm="yes")


def test_testnet_and_mainnet_keys_never_load_together(monkeypatch):
    monkeypatch.setenv("HL_TESTNET_API_WALLET_KEY", "0x" + "11" * 32)
    monkeypatch.setenv("HL_TESTNET_ACCOUNT_ADDRESS", "0x" + "22" * 20)
    monkeypatch.setenv("HL_MAINNET_API_WALLET_KEY", "0x" + "33" * 32)
    monkeypatch.setenv("HL_MAINNET_ACCOUNT_ADDRESS", "0x" + "44" * 20)
    with pytest.raises(VenueError):
        venue_mod.load_credentials("testnet")


# --- B12: kill switch cancel pass -------------------------------------------


async def test_kill_engage_cancels_open_paper_orders(pool):
    _run_id, intent = await seed_run(pool)
    res = await execute_approved(pool, intent.intent_id)
    assert res.state == "filled"
    # leave the protective stop live, as a real venue would
    stop_cloid = await pool.fetchval(
        "SELECT cloid FROM orders WHERE order_role='stop' AND state='acknowledged'")

    report = await kill.engage(pool, NET, actor="operator", reason="operator halt",
                               cancel_apply=True)
    assert report is not None and stop_cloid in report["cancelled"]
    assert (await pool.fetchval("SELECT state FROM orders WHERE cloid=$1", stop_cloid)) \
        == "cancelled"
    assert await pool.fetchval(
        "SELECT count(*) FROM audit_log WHERE action='kill_cancel_pass'") == 1
    # a filled entry is terminal and untouched
    assert (await pool.fetchval("SELECT state FROM orders WHERE id=$1", res.order_id)) \
        == "filled"


async def test_kill_engage_without_apply_only_blocks(pool):
    _run_id, intent = await seed_run(pool)
    await execute_approved(pool, intent.intent_id)
    await kill.engage(pool, NET, actor="operator", reason="halt")
    stop_state = await pool.fetchval(
        "SELECT state FROM orders WHERE order_role='stop'")
    assert stop_state == "acknowledged"  # dry: nothing cancelled without --apply


# --- B13: rounding, min notional after the floor ---------------------------


def test_rounding_rules_for_perps():
    assert round_size(Decimal("5.987654"), 3) == Decimal("5.987")   # floor, never up
    assert round_price(Decimal("123456.789"), 5) == Decimal("123460")   # 5 sig figs
    # 5 significant figures wins over the decimal cap: 100.1234567 -> 100.12
    assert round_price(Decimal("100.1234567"), 4) == Decimal("100.12")
    # the (6 - szDecimals) decimal cap binds for sub-$1 prices
    assert round_price(Decimal("0.0001234567"), 0) == Decimal("0.000123")
    with pytest.raises(RoundError):
        check_min_notional(Decimal("0.05"), Decimal("100"))
    check_min_notional(Decimal("0.1"), Decimal("100"))   # exactly $10 passes


async def test_min_notional_is_checked_after_the_size_floor(pool):
    """10.00 notional at mark 3 floors to 3.33333 -> 9.99999 < venue minimum."""
    _run_id, intent = await seed_run(pool, notional="10", at=datetime.now(tz=UTC))
    await pool.execute("UPDATE mark_prices SET mark_price='3', oracle_price='3'")
    await pool.execute("UPDATE candles SET close='3', open='3', high='3', low='3'")
    res = await execute_approved(pool, intent.intent_id)
    assert res.status == "refused" and "below venue minimum" in res.reason
    assert await pool.fetchval("SELECT count(*) FROM orders") == 0


def test_ioc_and_alo_tifs_reach_the_state_machine_mapping():
    assert om.TRANSITIONS["submitted"] >= {"expired", "rejected", "acknowledged"}


# --- reconciliation --------------------------------------------------------


async def test_reconciliation_reports_diffs_and_never_overwrites(pool, monkeypatch):
    monkeypatch.setattr(settings, "network", "testnet")
    async with pool.acquire() as conn:
        # local: one live order the venue does not know, one whose size drifted
        await conn.execute(
            """INSERT INTO orders (intent_id, network, venue, symbol, side, order_type,
                                   tif, size, cloid, venue_oid, state, order_role)
               VALUES
                 (gen_random_uuid(),'testnet','hyperliquid','BTC','buy','limit','Gtc',
                  2,'0xlocal1','111','acknowledged','entry'),
                 (gen_random_uuid(),'testnet','hyperliquid','ETH','buy','limit','Gtc',
                  3,'0xlocal2','222','acknowledged','entry')""")
    fake = FakeVenue(open_orders=[
        {"cloid": "0xlocal2", "oid": "222", "coin": "ETH", "sz": "9"},
        {"cloid": "0xvenue9", "oid": "999", "coin": "SOL", "sz": "1"},
    ])
    out = await rec.reconcile(pool, "testnet", venue=fake)
    diffs = out["diffs"]
    assert [d["cloid"] for d in diffs["local_only"]] == ["0xlocal1"]
    assert [d["cloid"] for d in diffs["venue_only"]] == ["0xvenue9"]
    assert [d["cloid"] for d in diffs["size_mismatch"]] == ["0xlocal2"]
    st = await pool.fetchval("SELECT state FROM orders WHERE cloid='0xlocal2'")
    assert st == "acknowledged"                       # never overwritten
    row = await pool.fetchrow("SELECT diffs, finished_at FROM reconciliations")
    assert row["finished_at"] is not None
    assert json.loads(row["diffs"])["venue_only"][0]["cloid"] == "0xvenue9"


async def test_reconciliation_detects_a_venue_state_mismatch(pool):
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO orders (intent_id, network, venue, symbol, side, order_type,
                                   tif, size, cloid, state, order_role)
               VALUES (gen_random_uuid(),'testnet','hyperliquid','BTC','buy','limit','Gtc',
                       2,'0xgone','acknowledged','entry')""")

    class GoneVenue(FakeVenue):
        async def open_orders(self):
            return []

        async def order_status_by_cloid(self, cloid):
            return {"status": "order", "order": {"status": "filled", "oid": "1"}}

    out = await rec.reconcile(pool, "testnet", venue=GoneVenue())
    assert out["diffs"]["state_mismatch"][0]["venue_status"] == "filled"
    assert (await pool.fetchval("SELECT state FROM orders WHERE cloid='0xgone'")) == \
        "acknowledged"


async def test_paper_reconcile_has_no_external_state(pool):
    out = await rec.reconcile(pool, "paper")
    assert out["diffs"]["note"].startswith("paper venue has no external state")
    assert await pool.fetchval("SELECT count(*) FROM reconciliations") == 1


async def test_reconcile_is_read_only_by_default(monkeypatch):
    src = open(rec.__file__).read()
    assert "READ_ONLY = True" in src


# --- operator API surface (no venue, no network) ---------------------------


def test_operator_routes_require_the_password_and_are_not_agent_reachable(monkeypatch):
    from fastapi.testclient import TestClient

    from app import api as api_mod

    monkeypatch.setattr(settings, "operator_password", "")
    client = TestClient(api_mod.app)   # no lifespan: routes check before touching the pool
    for path in ("/api/network", "/api/mainnet/unlock", "/api/mainnet/lock"):
        r = client.post(path, json={"network": "paper", "confirm": "UNLOCK MAINNET"})
        assert r.status_code == 503, (path, r.status_code)

    monkeypatch.setattr(settings, "operator_password", "secret")
    r = client.post("/api/network", json={"network": "paper"})
    assert r.status_code == 401
    r = client.post("/api/mainnet/unlock", json={"confirm": "UNLOCK MAINNET"})
    assert r.status_code == 401


def test_exec_router_has_no_chat_or_agent_route():
    from app.exec.api import router

    paths = {r.path for r in router.routes}
    assert paths == {"/api/network", "/api/mainnet/unlock", "/api/mainnet/lock",
                     "/api/orders", "/api/positions", "/api/exec/latency"}


async def test_executor_refuses_an_intent_it_cannot_find(pool):
    with pytest.raises(exec_runner.ExecRefused):
        await execute_approved(pool, uuid4())


async def test_pipeline_auto_mode_executes_after_a_pass(pool, monkeypatch, tmp_path):
    """The pipeline hook: auto mode + gate pass + PM approve -> an order exists."""
    import yaml

    from app.agents.providers import Budget, FakeProvider, ProviderSet
    from app.agents.runner import hour_trunc, run_one
    from app.risk import limits as limits_mod

    cfg = yaml.safe_load((limits_mod.CONFIG_DIR / "risk.paper.yaml").read_text())
    cfg["mode"] = "auto"
    (tmp_path / "risk.paper.yaml").write_text(yaml.safe_dump(cfg))
    monkeypatch.setattr(limits_mod, "CONFIG_DIR", tmp_path)

    as_of = hour_trunc(datetime.now(tz=UTC))
    for h in range(6, -1, -1):
        await store.insert_candles(
            pool, [(V, "BTC", "1h", as_of - timedelta(hours=h), "99", "102", "98",
                    "100", "10")])
        await store.insert_funding(
            pool, [(V, "BTC", as_of - timedelta(hours=h), "0.00001", None)])
    await store.insert_marks(pool, [(V, "BTC", as_of, "100", None)])

    providers = ProviderSet({"free": FakeProvider(), "paid": FakeProvider("fake-paid")})
    outcome = await run_one(pool, "BTC", as_of, "free", providers, Budget(),
                            {"profiles": {}})
    assert outcome.status == "completed" and outcome.gate_verdict == "pass"
    assert await pool.fetchval("SELECT count(*) FROM approvals") == 1  # auto claim row
    entry = await pool.fetchrow(
        "SELECT state, size, mark_ts FROM orders WHERE intent_id=$1 AND order_role='entry'",
        outcome.intent_id)
    assert entry is not None and entry["state"] == "filled"
    assert Decimal(entry["size"]) == Decimal("5")
