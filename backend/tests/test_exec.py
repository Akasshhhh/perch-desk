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

import httpx
import pytest

from app.agents.persist import insert_agent_output, insert_decision, insert_run
from app.agents.providers import Usage
from app.config import settings
from app.contracts import GateMode, OrderIntent
from app.exec import hyperliquid as hl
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


async def seed_market(pool, symbol="BTC", at=None, price="100", network=NET):
    at = at or datetime.now(tz=UTC)
    await store.insert_candles(pool, [(V, symbol, "1h", at, "99", "101", "98", price, "10")])
    await store.insert_marks(pool, [(V, symbol, at, price, None)])
    if network != "paper":
        # The gate prices a testnet/mainnet order off the TARGET network's mark.
        await store.upsert_network_marks(pool, [(network, V, symbol, at, price, None)])
    return at


async def seed_run(pool, *, symbol="BTC", notional="500", pm="approve",
                   network=NET, with_ticket=True, approved=True,
                   at=None, price="100", **intent_kw) -> tuple[UUID, OrderIntent]:
    """A run + intent + PM decision, mirrored from the pipeline's persistence.

    `approved=False` leaves the ticket pending for approval-flow tests; the default
    approves it the way an operator would, so the executor can claim it.
    """
    at = await seed_market(pool, symbol, at, price=price, network=network)
    run_id = await insert_run(pool, as_of=at, symbol=symbol, network=network,
                              model_profile="test")
    intent = mk_intent(run_id=run_id, as_of=at, symbol=symbol,
                       notional_usd=Decimal(notional), **intent_kw)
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


# --- account identity: the MASTER owns every read, the agent only signs ------

KEY = "0x" + "11" * 32          # throwaway test key; derives a deterministic signer
SIGNER = hl.signer_address(KEY)
MASTER = "0x" + "a1" * 20
AGENT = "0x" + "b2" * 20


class FakeInfo:
    """Mocked `/info` + read methods; records every address it was asked about.

    `orderStatus` defaults to the LIVE nested shape, where the order sits one level
    deeper than the legacy flat reply; `order_status=...` overrides the raw reply
    (e.g. `{"status": "unknownOid"}`) and `order_status_shape="flat"` restores the
    older shape. Defaulting to nested keeps the tests from passing on a shape the
    venue no longer sends.
    """

    def __init__(self, roles: dict[str, dict], *, role_error: bool = False,
                 order_status: dict | None = None, order_status_shape: str = "nested",
                 fills: list | None = None, book: dict | None = None):
        self.roles = {k.lower(): v for k, v in roles.items()}
        self.role_error = role_error
        self.order_status = order_status
        self.order_status_shape = order_status_shape
        self.fills = [{"oid": 42, "tid": 7}] if fills is None else fills
        self.book = book
        self.calls: list[tuple[str, dict]] = []

    def post(self, path, body):
        self.calls.append((path, dict(body)))
        if body["type"] == "userRole":
            if self.role_error:
                raise ConnectionError("venue lookup down")
            return self.roles.get(body["user"].lower(), {"role": None})
        if body["type"] == "l2Book":
            return self.book or {"levels": [[], []]}
        if body["type"] == "orderStatus":
            if self.order_status is not None:
                return self.order_status
            if self.order_status_shape == "flat":
                return {"status": "order", "order": {"status": "open", "oid": "42"}}
            return {"status": "order", "order": {
                "order": {"coin": "BTC", "oid": 42, "cloid": body.get("oid"),
                          "origSz": "1", "sz": "0", "limitPx": "100"},
                "status": "open", "statusTimestamp": 1}}
        raise AssertionError(f"unexpected /info request: {body['type']}")

    def meta(self):
        self.calls.append(("meta", {}))
        return {"universe": [{"name": "BTC", "szDecimals": 5},
                             {"name": "ETH", "szDecimals": 4},
                             {"name": "SOL", "szDecimals": 2}]}

    def open_orders(self, address):
        self.calls.append(("open_orders", {"address": address}))
        return [{"cloid": "0x1", "oid": "1"}]

    def user_state(self, address):
        self.calls.append(("user_state", {"address": address}))
        return {"assetPositions": [], "marginSummary": {}, "withdrawable": "500"}

    def user_fills(self, address):
        self.calls.append(("user_fills", {"address": address}))
        return list(self.fills)


def _hl_venue(info, *, account=MASTER, key=KEY, read_only=True):
    creds = venue_mod.Credentials("testnet", account, key, "https://x")
    return venue_mod.HyperliquidVenue(creds, read_only=read_only, info=info)


MASTER_AND_AGENT = {MASTER: {"role": "user"},
                    SIGNER: {"role": "agent", "data": {"user": MASTER}}}


class FakeVenue:
    """Deterministic venue double. Records every submit so tests can count them."""

    # The active network, like the real venue the executor builds for it.
    network = settings.network

    def __init__(self, *, sz_decimals: int = 5, ack: str = "fill",
                 timeout: bool = False, venue_has_order: bool = False,
                 open_orders: list | None = None, fill_size: Decimal | None = None,
                 venue_status: str | None = None, venue_fills: list | None = None,
                 cancel_ok: bool = True, no_price: bool = False,
                 lookup_fails: bool = False, submit_error: BaseException | None = None,
                 verify_ack: bool = False, status_shape: str = "flat",
                 user_fills: list | None = None, book: dict | None = None,
                 fill_px: Decimal | None = None):
        self.sz = sz_decimals
        self.ack = ack
        # The price the target venue actually filled at — a book away from the gate's
        # mark is what makes an intent's stop land on the wrong side.
        self.fill_px = fill_px
        # A venue with an independent ledger verifies a fill ack against `/info`
        # before the executor records anything (HyperliquidVenue sets this).
        self.verify_ack = verify_ack
        # An exception no code path anticipated (the live AttributeError on a str
        # cloid). It must still be recovered, not escape and strand the row.
        self.submit_error = submit_error
        # A submit timeout hits the FIRST order only: the stop that follows a
        # recovered fill is a separate submission and must still land.
        self.timeouts_left = 1 if timeout else 0
        self.venue_has_order = venue_has_order
        self.fill_size = fill_size
        self.venue_status = venue_status
        self.venue_fills = venue_fills or []
        self.user_fills = user_fills or []
        self.cancel_ok = cancel_ok
        self.no_price = no_price
        self.lookup_fails = lookup_fails
        self.status_shape = status_shape
        # A book away from the gate mark, keyed by side: {"buy": ask, "sell": bid}.
        self.book = book
        self.submits: list[VenueOrder] = []
        self.cancelled: list[str] = []
        self._open = open_orders or []

    async def sz_decimals(self, symbol: str) -> int:
        return self.sz

    async def best_price(self, symbol: str, side: str) -> Decimal | None:
        return self.book[side] if self.book else None

    async def submit(self, order: VenueOrder) -> VenueAck:
        if self.submit_error is not None:
            raise self.submit_error
        if self.timeouts_left > 0:
            self.timeouts_left -= 1
            raise TimeoutError("simulated submit timeout")
        self.submits.append(order)
        if self.ack == "reject":
            return VenueAck(accepted=False, ack_ts=datetime.now(tz=UTC),
                            reject_reason="insufficient margin")
        if self.ack == "rest":
            return VenueAck(accepted=True, ack_ts=datetime.now(tz=UTC), resting=True,
                            venue_oid="9001")
        if order.trigger_price is not None:
            # A protective stop rests until the market reaches it — it does not fill
            # on submission, and a test double that filled it would hide that.
            return VenueAck(accepted=True, ack_ts=datetime.now(tz=UTC), resting=True,
                            venue_oid="9002")
        if self.fill_size is not None:
            size = self.fill_size
        else:
            size = order.size if self.ack == "fill" else order.size / 2
        return VenueAck(accepted=True, ack_ts=datetime.now(tz=UTC), venue_oid="9001",
                        filled_size=size,
                        avg_price=None if self.no_price
                        else (self.fill_px or Decimal("100")),
                        fee_usd=Decimal("0.35"), venue_fill_id=f"{order.cloid}:0")

    async def cancel(self, cloid: str, symbol: str = "") -> bool:
        self.cancelled.append(cloid)
        return self.cancel_ok

    async def open_orders(self) -> list[dict]:
        return self._open

    async def positions(self) -> list[dict]:
        return []

    async def account(self) -> dict:
        return {"network": self.network}

    async def order_status_by_cloid(self, cloid: str) -> dict | None:
        if self.lookup_fails:
            raise TimeoutError("simulated orderStatus outage")
        status = self.venue_status or ("open" if self.venue_has_order else None)
        if status is None:
            return None
        if self.status_shape == "nested":
            return {"status": "order", "order": {
                "order": {"coin": "BTC", "oid": 9001, "cloid": cloid},
                "status": status, "statusTimestamp": 1}}
        return {"status": "order", "order": {"status": status, "oid": "9001"}}

    async def fills_by_cloid(self, cloid: str) -> list[dict]:
        if self.lookup_fails:
            raise TimeoutError("simulated fills outage")
        return list(self.venue_fills)

    async def fills(self) -> list[dict]:
        """The account's fill ledger (`user_fills`): reconcile diffs it per oid."""
        return list(self.user_fills)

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
    # 300 / the IOC's crossing price (paper books the mark + 10 bps = 100.1)
    assert Decimal(size) == Decimal("2.99700")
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
    # 200 / the IOC's crossing price (100.1), never 200 / the gate mark
    assert Decimal(await pool.fetchval("SELECT size FROM orders WHERE intent_id=$1",
                                       intent.intent_id)) == Decimal("1.99800")


# --- B5: a timeout is never a second order ----------------------------------


async def test_submit_timeout_with_venue_order_recovers_by_cloid_single_order(pool):
    _run_id, intent = await seed_run(pool, with_ticket=False)
    await pool.execute(
        "INSERT INTO approvals (intent_id, run_id, status) VALUES ($1,$2,'approved')",
        intent.intent_id, intent.run_id)
    fake = FakeVenue(timeout=True, venue_has_order=True)
    res = await execute_approved(pool, intent.intent_id, venue=fake)
    assert res.status == "executed" and res.state == "acknowledged"
    assert res.reason and "recovered" in res.reason
    assert await pool.fetchval("SELECT count(*) FROM orders") == 1
    assert len(fake.submits) == 0                      # nothing was really submitted
    assert await pool.fetchval(
        "SELECT count(*) FROM audit_log WHERE action='exec_recovered'") == 1


async def test_submit_timeout_that_really_filled_recovers_the_fill_not_expired(pool):
    """The venue unknown-oid path is the ONLY path to `expired`. A filled order that
    timed out locally must ingest its fill and move the position, or the gate would
    read flat exposure while the venue holds a position."""
    _run_id, intent = await seed_run(pool, with_ticket=False, notional="500")  # size 5
    await pool.execute(
        "INSERT INTO approvals (intent_id, run_id, status) VALUES ($1,$2,'approved')",
        intent.intent_id, intent.run_id)
    fake = FakeVenue(timeout=True, venue_status="filled",
                     venue_fills=[{"tid": "t1", "px": "100.05", "sz": "5",
                                   "fee": "0.35"}])
    res = await execute_approved(pool, intent.intent_id, venue=fake)
    assert res.state == "filled" and res.filled_size == "5"
    order = await pool.fetchrow("SELECT state, filled_size, venue_oid FROM orders "
                                "WHERE id=$1", res.order_id)
    assert order["state"] == "filled" and Decimal(order["filled_size"]) == 5
    assert order["venue_oid"] == "9001"
    pos = await pool.fetchrow("SELECT size FROM positions WHERE network=$1 "
                              "AND symbol='BTC'", NET)
    assert pos is not None and Decimal(pos["size"]) == 5
    assert await pool.fetchval("SELECT count(*) FROM fills WHERE order_id=$1",
                               res.order_id) == 1
    # the protective stop landed for the filled size; no second ENTRY was sent
    assert len(fake.submits) == 1 and fake.submits[0].reduce_only is True
    assert Decimal(fake.submits[0].size) == 5
    assert await pool.fetchval(
        "SELECT count(*) FROM audit_log WHERE action='exec_expired'") == 0


async def test_submit_timeout_without_venue_order_or_fills_expires(pool):
    _run_id, intent = await seed_run(pool, with_ticket=False)
    await pool.execute(
        "INSERT INTO approvals (intent_id, run_id, status) VALUES ($1,$2,'approved')",
        intent.intent_id, intent.run_id)
    res = await execute_approved(pool, intent.intent_id, venue=FakeVenue(timeout=True))
    assert res.status == "refused" and res.state == "expired"
    assert await pool.fetchval("SELECT count(*) FROM orders") == 1
    assert await pool.fetchval(
        "SELECT count(*) FROM audit_log WHERE action='exec_expired'") == 1
    assert await pool.fetchval("SELECT count(*) FROM fills") == 0


async def test_a_hung_sdk_call_times_out_and_defers_without_a_second_order(pool,
                                                                           monkeypatch):
    """Live: one SDK submit hung for 13 minutes — the row sat `submitted` and the
    caller waited. The adapter now bounds the call (`VENUE_SUBMIT_TIMEOUT_S`), and a
    hang DEFERS: the worker thread may still land the order, so the row keeps its
    cloid (no expire, no resubmit) and the retry cannot open a second entry."""
    import time

    info = FakeInfo(MASTER_AND_AGENT)
    creds = venue_mod.Credentials("testnet", MASTER, KEY, "https://x")
    v = venue_mod.HyperliquidVenue(creds, read_only=False, info=info, exchange=object())
    monkeypatch.setattr(settings, "venue_submit_timeout_s", 0.05)
    monkeypatch.setattr(hl, "place_order", lambda *a, **k: time.sleep(0.4) or {})

    with pytest.raises(venue_mod.SubmitTimeout):
        await v.submit(VenueOrder(network="testnet", symbol="BTC", side="buy",
                                  size=Decimal("0.01"), price=Decimal("100"),
                                  order_type="market", tif="Ioc", cloid="0x" + "cd" * 16))

    # and the executor path: a SubmitTimeout is deferred, never expired/resubmitted
    _run_id, intent = await seed_run(pool, with_ticket=False)
    await pool.execute(
        "INSERT INTO approvals (intent_id, run_id, status) VALUES ($1,$2,'approved')",
        intent.intent_id, intent.run_id)
    hung = FakeVenue(submit_error=venue_mod.SubmitTimeout("simulated 13-minute hang"))
    res = await execute_approved(pool, intent.intent_id, venue=hung)
    assert res.status == "deferred" and res.state == "submitted", res.reason
    assert hung.submits == []                                   # nothing was sent
    assert await pool.fetchval("SELECT count(*) FROM orders") == 1
    assert await pool.fetchval(
        "SELECT count(*) FROM audit_log WHERE action='exec_deferred'") == 1
    assert await pool.fetchval(
        "SELECT count(*) FROM audit_log WHERE action='exec_expired'") == 0

    # an operator retry reuses the same cloid: the live-entry index refuses a second
    await pool.execute("UPDATE approvals SET claimed_at=NULL WHERE intent_id=$1",
                       intent.intent_id)
    retry = await execute_approved(pool, intent.intent_id, venue=FakeVenue())
    assert retry.status == "noop", retry.reason
    assert await pool.fetchval(
        "SELECT count(*) FROM orders WHERE order_role='entry'") == 1


async def test_expired_attempt_retries_with_a_fresh_cloid_and_one_order(pool):
    """A wedged attempt is not permanent: once attempt 0 is terminal the retry gets
    attempt 1 (new cloid) and exactly one order reaches the venue."""
    _run_id, intent = await seed_run(pool, with_ticket=False)
    await pool.execute(
        "INSERT INTO approvals (intent_id, run_id, status) VALUES ($1,$2,'approved')",
        intent.intent_id, intent.run_id)
    first = await execute_approved(pool, intent.intent_id, venue=FakeVenue(timeout=True))
    assert first.state == "expired"
    # the operator re-queues the ticket after the failed attempt consumed the claim
    await pool.execute("UPDATE approvals SET claimed_at=NULL WHERE intent_id=$1",
                       intent.intent_id)

    fake = FakeVenue()
    second = await execute_approved(pool, intent.intent_id, venue=fake)
    assert second.status == "executed" and second.state == "filled"
    rows = await pool.fetch(
        """SELECT cloid, attempt, state FROM orders
            WHERE intent_id=$1 AND order_role='entry' ORDER BY attempt""", intent.intent_id)
    assert [r["attempt"] for r in rows] == [0, 1]
    assert rows[0]["cloid"] != rows[1]["cloid"]
    assert rows[0]["state"] == "expired" and rows[1]["state"] == "filled"
    assert len([s for s in fake.submits if not s.reduce_only]) == 1  # one ENTRY only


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
    # sized off the crossing price (mark + 10 bps), capped by the gated $500
    assert Decimal(order["size"]) == Decimal("4.99500")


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
    assert Decimal(fill["fee_usd"]).quantize(Decimal("0.01")) == Decimal("0.35")  # ~500 * 7bps
    pos = await pool.fetchrow("SELECT size FROM positions WHERE network=$1 AND symbol='BTC'",
                              NET)
    assert Decimal(pos["size"]) == Decimal("4.99500")

    lat = await pool.fetchrow("SELECT market_data_ts, ack_ts, latency_ms, submit_ts, "
                              "venue_rtt_ms FROM latency_samples WHERE order_id=$1",
                              res.order_id)
    assert lat is not None and lat["latency_ms"] >= 0
    assert lat["ack_ts"] >= lat["market_data_ts"]
    # Both numbers end at the same local ack clock; the RTT starts at submit and the
    # spec metric starts at the gate's mark, which predates submit — so latency >= rtt.
    assert lat["submit_ts"] is not None and lat["submit_ts"] <= lat["ack_ts"]
    assert lat["venue_rtt_ms"] is not None and lat["venue_rtt_ms"] >= 0
    assert lat["submit_ts"] >= lat["market_data_ts"]
    assert lat["latency_ms"] >= lat["venue_rtt_ms"]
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
    intent = mk_intent(run_id=run_id, as_of=at, notional_usd=Decimal("100"))
    await insert_agent_output(pool, run_id, role="trader", stage="intent", model="test",
                              content=intent.model_dump(), usage=Usage())
    await insert_decision(pool, run_id, intent_id=intent.intent_id, approved=True,
                          action="approve", final_notional=Decimal("100"), reasons=["x"])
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


async def test_kill_cancel_pass_reaches_an_in_flight_order_and_its_stop(pool):
    """`intent`/`checked`/`submitted` have a `cancelled` edge: one conditional
    UPDATE + a kill event per row, never a `failed` row."""
    _run_id, filled = await seed_run(pool)
    res = await execute_approved(pool, filled.intent_id)
    assert res.state == "filled"
    stop_cloid = await pool.fetchval(
        "SELECT cloid FROM orders WHERE order_role='stop' AND state='acknowledged'")

    _rid, live = await seed_run(pool)
    entry_cloid = om.derive_cloid(live.intent_id, "entry")
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO orders (intent_id, network, venue, symbol, side, order_type,
                                   tif, size, price, cloid, state, order_role)
               VALUES ($1,$2,'hyperliquid','BTC','buy','limit','Gtc',1,100,$3,'submitted',
                       'entry')""", live.intent_id, NET, entry_cloid)

    report = await kill.engage(pool, NET, actor="operator", reason="operator halt",
                               cancel_apply=True)
    assert report["failed"] == []
    assert set(report["cancelled"]) == {entry_cloid, stop_cloid}
    assert (await pool.fetchval("SELECT state FROM orders WHERE cloid=$1", entry_cloid)) \
        == "cancelled"
    assert (await pool.fetchval("SELECT state FROM orders WHERE cloid=$1", stop_cloid)) \
        == "cancelled"
    ev = await pool.fetchrow(
        """SELECT reason, payload FROM order_events
            WHERE to_state='cancelled' AND payload->>'cloid'=$1""", entry_cloid)
    assert ev is not None and "kill_switch" in ev["reason"]
    assert await pool.fetchval(
        "SELECT count(*) FROM orders WHERE state IN ('intent','checked','submitted')") == 0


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
    # the mark moved under the seeded stop (98); keep the stop on the right side so
    # this test stays about the size floor
    await pool.execute(
        """UPDATE agent_outputs SET content = content || '{"stop_loss": "2"}'::jsonb
            WHERE run_id=$1 AND stage='intent'""", intent.run_id)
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


# --- reconciliation covers POSITIONS, not just open orders -------------------


class PosVenue(FakeVenue):
    """A fake venue with a position ledger; which side is a diff is the test."""

    def __init__(self, positions: list[dict] | None = None, **kw):
        super().__init__(**kw)
        self._positions = positions or []

    async def positions(self) -> list[dict]:
        return list(self._positions)


async def test_reconcile_reports_position_diffs_not_just_orders(pool):
    """The live gap: every order matched, a local dust position survived unseen."""
    await pool.execute(
        "INSERT INTO positions (network, symbol, size, entry_price) "
        "VALUES ('testnet','BTC',0.00001,47235)")
    out = await rec.reconcile(pool, "testnet", venue=PosVenue())   # venue flat
    diffs = out["diffs"]
    assert [d["symbol"] for d in diffs["local_position_only"]] == ["BTC"]
    assert Decimal(diffs["local_position_only"][0]["local_size"]) == Decimal("0.00001")
    assert diffs["position_mismatch"] == [] and diffs["venue_position_only"] == []
    row = await pool.fetchrow("SELECT diffs FROM reconciliations")
    assert json.loads(row["diffs"])["local_position_only"][0]["symbol"] == "BTC"

    # a matching size is clean
    out = await rec.reconcile(pool, "testnet",
                              venue=PosVenue([{"symbol": "BTC", "size": "0.00001"}]))
    assert out["diffs"]["position_mismatch"] == [] and \
        out["diffs"]["local_position_only"] == [] and \
        out["diffs"]["venue_position_only"] == []

    # differing sizes are a mismatch; a venue symbol local never had is venue-only
    out = await rec.reconcile(pool, "testnet", venue=PosVenue([
        {"symbol": "BTC", "size": "0.5"},
        {"symbol": "ETH", "size": "-1.5", "entry_price": "2000"}]))
    assert [(d["symbol"], d["venue_size"]) for d in out["diffs"]["position_mismatch"]] == \
        [("BTC", "0.5")]
    assert [d["symbol"] for d in out["diffs"]["venue_position_only"]] == ["ETH"]


async def test_reconcile_position_diffs_ignore_zero_rows_on_both_sides(pool):
    await pool.execute(
        "INSERT INTO positions (network, symbol, size) VALUES ('testnet','BTC',0)")
    out = await rec.reconcile(pool, "testnet",
                              venue=PosVenue([{"symbol": "BTC", "size": "0"}]))
    d = out["diffs"]
    assert d["position_mismatch"] + d["local_position_only"] + d["venue_position_only"] == []


async def test_adopt_positions_sets_local_to_the_venue_and_audits(pool):
    """Local dust the venue never held -> adopted to 0, audited; a venue-only
    position lands in a new local row; no order is ever placed or cancelled."""
    await pool.execute(
        "INSERT INTO positions (network, symbol, size, entry_price) "
        "VALUES ('testnet','BTC',0.00001,47235)")
    venue = PosVenue([{"symbol": "ETH", "size": "2.5", "entry_price": "2000"}])
    out = await rec.resolve_positions(pool, "testnet", reason="venue_dust", venue=venue)
    assert out["changed"] == 2
    pos = {r["symbol"]: r for r in await pool.fetch(
        "SELECT symbol, size, entry_price FROM positions WHERE network='testnet'")}
    assert Decimal(pos["BTC"]["size"]) == 0 and pos["BTC"]["entry_price"] is None
    assert Decimal(pos["ETH"]["size"]) == Decimal("2.5")
    assert Decimal(pos["ETH"]["entry_price"]) == 2000

    audits = await pool.fetch(
        "SELECT actor, network, payload FROM audit_log WHERE action='positions_adopted'")
    assert len(audits) == 1
    payload = json.loads(audits[0]["payload"])
    assert payload["reason"] == "venue_dust"
    before = {a["symbol"]: a["before"] for a in payload["adopted"]}
    assert Decimal(before["BTC"]["size"]) == Decimal("0.00001")
    assert venue.submits == [] and venue.cancelled == []   # adoption never touches orders

    # a second reconcile is clean, and the reason is mandatory
    assert (await rec.reconcile(pool, "testnet", venue=venue))["diffs"][
        "position_mismatch"] == []
    with pytest.raises(ValueError):
        await rec.resolve_positions(pool, "testnet", reason="", venue=venue)
    with pytest.raises(ValueError):
        await rec.resolve_positions(pool, "paper", reason="nope")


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


async def test_latency_endpoint_reports_the_spec_metric_and_the_venue_rtt(pool):
    """Two percentiles from one sample set; a pre-migration row (no submit_ts, no
    venue_rtt_ms) neither breaks the response nor pollutes the RTT percentiles."""
    from app import api as api_mod

    _run_id, intent = await seed_run(pool, notional="500")
    res = await execute_approved(pool, intent.intent_id)
    await pool.execute(
        """INSERT INTO latency_samples (order_id, network, market_data_ts, ack_ts,
                                        latency_ms)
           VALUES ($1,$2, now() - interval '2 minutes', now() - interval '1 minute',
                   61000)""", res.order_id, NET)

    api_mod.app.state.pool = pool
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api_mod.app),
                                 base_url="http://test") as c:
        body = (await c.get("/api/exec/latency")).json()

    assert body["samples"] == 2 and body["p50_ms"] is not None
    assert body["p95_ms"] == 61000                        # unchanged spec metric
    assert body["venue_rtt_samples"] == 1                 # the old row has no RTT
    assert body["venue_rtt_p50_ms"] is not None
    assert body["venue_rtt_p95_ms"] is not None
    assert 0 <= body["venue_rtt_p50_ms"] <= body["venue_rtt_p95_ms"] <= body["p95_ms"]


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
    # The IOC is priced to cross the book (paper's book IS the mark: +10 bps), so
    # the size shrinks to keep size x price under the gated $500 — never above it.
    assert Decimal("4.99") < Decimal(entry["size"]) <= Decimal("5")


# --- independent review fixes -------------------------------------------------


async def test_late_kill_engage_between_gate_and_submit_never_sends(pool, monkeypatch):
    """Finding 4: the kill switch is re-read immediately before `venue.submit`."""
    _run_id, intent = await seed_run(pool)
    calls = {"n": 0}

    async def flaky(_pool, _network):
        calls["n"] += 1
        return calls["n"] > 1        # clear after the gate, engaged before the wire

    monkeypatch.setattr(exec_runner, "is_engaged", flaky)
    fake = FakeVenue()
    res = await execute_approved(pool, intent.intent_id, venue=fake)
    assert res.status == "refused" and "before submit" in res.reason
    assert fake.submits == []
    state = await pool.fetchval("SELECT state FROM orders WHERE intent_id=$1",
                               intent.intent_id)
    assert state == "rejected"       # terminal: no live row is left behind


async def test_expired_mainnet_unlock_between_gate_and_submit_never_sends(pool, monkeypatch):
    """Finding 10: the unlock window is re-read in the same breath as the kill switch."""
    monkeypatch.setattr(settings, "network", "mainnet")
    intent = await _seed_mainnet_ticket(pool)
    await unlock.unlock(pool, "mainnet", actor="operator", confirm="UNLOCK MAINNET")
    calls = {"n": 0}

    async def expiring(_pool, _network, now=None):
        calls["n"] += 1
        return calls["n"] == 1       # live when the venue is built, expired at the wire

    monkeypatch.setattr(exec_runner, "is_unlocked", expiring)
    fake = FakeVenue()
    monkeypatch.setattr(exec_runner, "build_venue", lambda *a, **k: fake)
    res = await execute_approved(pool, intent.intent_id)
    assert res.status == "refused" and "unlock expired" in res.reason
    assert fake.submits == []
    assert await pool.fetchval("SELECT state FROM orders WHERE intent_id=$1",
                               intent.intent_id) == "rejected"


async def test_submitted_notional_never_exceeds_the_gated_notional(pool):
    """Finding 7: no slippage wrapper — the gated notional is the hard ceiling."""
    _run_id, intent = await seed_run(pool, notional="500")
    fake = FakeVenue()
    res = await execute_approved(pool, intent.intent_id, venue=fake)
    assert res.status == "executed"
    entry = fake.submits[0]
    assert entry.size * entry.price <= intent.notional_usd

    # a limit price above the mark: the size shrinks so size x price stays under it
    _rid, limit_intent = await seed_run(pool, notional="500")
    limit_intent = OrderIntent.model_validate(
        {**limit_intent.model_dump(), "order_type": "limit", "limit_price": "104"})
    await pool.execute(
        "UPDATE agent_outputs SET content=$2::jsonb WHERE run_id=$1 AND stage='intent'",
        limit_intent.run_id, json.dumps(limit_intent.model_dump(), default=str))
    fake2 = FakeVenue()
    res2 = await execute_approved(pool, limit_intent.intent_id, venue=fake2)
    assert res2.status == "executed"
    assert fake2.submits[0].size * fake2.submits[0].price <= limit_intent.notional_usd


async def test_stop_is_sized_to_the_fill_and_resized_when_more_fills(pool):
    """Finding 6: 40% fill -> 40% stop; the rest fills later -> stop resized to 100%."""
    _run_id, intent = await seed_run(pool, with_ticket=False, notional="500")  # size 5
    await pool.execute(
        "INSERT INTO approvals (intent_id, run_id, status) VALUES ($1,$2,'approved')",
        intent.intent_id, intent.run_id)
    fake = FakeVenue(fill_size=Decimal("2"))
    res = await execute_approved(pool, intent.intent_id, venue=fake)
    assert res.state == "partially_filled"
    stop = await pool.fetchrow(
        """SELECT id, cloid, size, state, reduce_only FROM orders
            WHERE parent_order_id=$1 AND order_role='stop'""", res.order_id)
    assert stop is not None and Decimal(stop["size"]) == 2
    assert stop["state"] == "acknowledged" and stop["reduce_only"] is True

    later = FakeVenue(venue_status="filled",
                      venue_fills=[{"tid": "t1", "px": "100", "sz": "2", "fee": "0.2"},
                                   {"tid": "t2", "px": "100", "sz": "3", "fee": "0.2"}])
    out = await exec_runner.ingest_order(pool, res.order_id, venue=later)
    assert out.state == "filled"
    assert Decimal(await pool.fetchval("SELECT filled_size FROM orders WHERE id=$1",
                                       res.order_id)) == 5
    assert Decimal((await pool.fetchrow(
        "SELECT size FROM positions WHERE network=$1 AND symbol='BTC'", NET))["size"]) == 5
    stops = await pool.fetch(
        """SELECT size, state, cloid FROM orders
            WHERE parent_order_id=$1 AND order_role='stop' ORDER BY attempt""", res.order_id)
    assert [(Decimal(s["size"]), s["state"]) for s in stops] == [
        (2, "cancelled"), (5, "acknowledged")]
    assert later.cancelled == [stops[0]["cloid"]]
    # replaying the same fills changes nothing (idempotent by venue_fill_id)
    again = await exec_runner.ingest_order(pool, res.order_id, venue=later)
    assert again.state == "filled"
    assert await pool.fetchval("SELECT count(*) FROM fills WHERE order_id=$1",
                               res.order_id) == 2


async def test_resting_order_records_a_pending_stop_placed_on_first_fill(pool):
    _run_id, limit = await seed_run(pool, notional="500")
    limit = OrderIntent.model_validate(
        {**limit.model_dump(), "order_type": "limit", "limit_price": "100"})
    await pool.execute(
        "UPDATE agent_outputs SET content=$2::jsonb WHERE run_id=$1 AND stage='intent'",
        limit.run_id, json.dumps(limit.model_dump(), default=str))
    res = await execute_approved(pool, limit.intent_id, venue=FakeVenue(ack="rest"))
    assert res.state == "acknowledged"
    assert await pool.fetchval("SELECT count(*) FROM orders WHERE order_role='stop'") == 0
    assert await pool.fetchval(
        """SELECT count(*) FROM order_events
            WHERE order_id=$1 AND reason='stop_pending'""", res.order_id) == 1

    later = FakeVenue(venue_status="open",
                      venue_fills=[{"tid": "t9", "px": "100", "sz": "5", "fee": "0.35"}])
    out = await exec_runner.ingest_order(pool, res.order_id, venue=later)
    assert out.state == "filled"
    stop = await pool.fetchrow(
        "SELECT size, state, reduce_only FROM orders WHERE parent_order_id=$1 "
        "AND order_role='stop'", res.order_id)
    assert stop is not None and Decimal(stop["size"]) == 5
    assert stop["state"] == "acknowledged" and stop["reduce_only"] is True


# --- the live reject: an unrounded trigger price never reaches the venue -----


class StopRejectVenue(FakeVenue):
    """A venue that rejects ONLY the trigger order, exactly as the live one did:
    `triggerPx 47235.02` on BTC -> `Order has invalid price.`"""

    async def submit(self, order):
        if order.trigger_price is not None:
            self.submits.append(order)
            return VenueAck(accepted=False, ack_ts=datetime.now(tz=UTC),
                            reject_reason="Order has invalid price.")
        return await super().submit(order)


async def test_stop_trigger_is_rounded_to_the_venue_tick(pool):
    """Live: the raw stop (47235.02) was passed as `triggerPx` while only the limit
    price was rounded. BTC allows one price decimal, so the venue rejected the whole
    stop and the position stood unmanaged. The trigger leaves rounded now."""
    _run_id, intent = await seed_run(pool, price="47500",
                                     stop_loss=Decimal("47235.02"))
    fake = FakeVenue(fill_px=Decimal("47500"))   # the target book fills near the mark
    res = await execute_approved(pool, intent.intent_id, venue=fake)
    assert res.state == "filled", res

    stop = fake.submits[-1]
    assert stop.reduce_only is True and stop.trigger_price is not None
    # A sell trigger never fires later than intended: 47235.06 ceils at this price
    # (BTC allows one decimal and 5 sig figs, so the tick here is a whole unit).
    assert stop.trigger_price == Decimal("47236")
    assert str(stop.price) == "47236"
    row = await pool.fetchrow("SELECT price, state FROM orders WHERE id=$1",
                              res.stop_order_id)
    assert str(row["price"]) == "47236" and row["state"] == "acknowledged"


async def test_ensure_stop_replaces_a_rejected_stop_and_is_idempotent(pool):
    """Operator recovery for the live case: the entry filled, its stop was rejected,
    the position has no venue-side protection. `ensure_stop` places exactly one live
    reduce-only stop at the rounded price, and a second call changes nothing."""
    _run_id, intent = await seed_run(pool, price="47500",
                                     stop_loss=Decimal("47235.02"))
    res = await execute_approved(pool, intent.intent_id,
                                 venue=StopRejectVenue(fill_px=Decimal("47500")))
    assert res.state == "filled", res
    rejected = await pool.fetchrow(
        """SELECT id, cloid, state, reject_reason FROM orders
            WHERE parent_order_id=$1 AND order_role='stop'""", res.order_id)
    assert rejected["state"] == "rejected"
    assert rejected["reject_reason"] == "Order has invalid price."
    filled = Decimal(await pool.fetchval("SELECT filled_size FROM orders WHERE id=$1",
                                         res.order_id))

    venue = FakeVenue()
    out = await exec_runner.ensure_stop(pool, res.order_id, venue=venue,
                                        actor="operator")
    assert out["created"] is True and out["state"] == "acknowledged"
    assert out["stop_order_id"] != str(rejected["id"])
    assert str(out["trigger_price"]) == "47236"
    assert Decimal(out["size"]) == filled
    assert out["ack"]["accepted"] is True and out["ack"]["resting"] is True
    assert len(venue.submits) == 1
    assert venue.submits[0].reduce_only is True
    assert venue.submits[0].trigger_price == Decimal("47236")
    assert venue.submits[0].cloid != rejected["cloid"]      # a new attempt/cloid

    again = await exec_runner.ensure_stop(pool, res.order_id, venue=venue)
    assert again["created"] is False and again["stop_order_id"] == out["stop_order_id"]
    assert len(venue.submits) == 1                          # nothing re-sent
    assert await pool.fetchval(
        "SELECT count(*) FROM orders WHERE parent_order_id=$1 AND order_role='stop'",
        res.order_id) == 2
    assert await pool.fetchval(
        "SELECT count(*) FROM audit_log WHERE action='stop_ensured'") == 2

    with pytest.raises(exec_runner.ExecRefused, match="opening entry"):
        await exec_runner.ensure_stop(pool, UUID(out["stop_order_id"]), venue=venue)


async def test_ensure_stop_refuses_anything_but_a_filled_entry(pool):
    _run_id, limit = await seed_run(pool, notional="500")
    limit = OrderIntent.model_validate(
        {**limit.model_dump(), "order_type": "limit", "limit_price": "100"})
    await pool.execute(
        "UPDATE agent_outputs SET content=$2::jsonb WHERE run_id=$1 AND stage='intent'",
        limit.run_id, json.dumps(limit.model_dump(), default=str))
    res = await execute_approved(pool, limit.intent_id, venue=FakeVenue(ack="rest"))
    assert res.state == "acknowledged"
    with pytest.raises(exec_runner.ExecRefused, match="needs a filled entry"):
        await exec_runner.ensure_stop(pool, res.order_id, venue=FakeVenue())
    assert await pool.fetchval(
        "SELECT count(*) FROM orders WHERE order_role='stop'") == 0


def test_an_unrounded_trigger_never_reaches_the_sdk():
    """The adapter is the last boundary: a trigger it cannot round is refused
    outright, so no caller can reproduce the live invalid-price reject."""
    seen: dict = {}

    class FakeExchange:
        def order(self, **kw):
            seen.clear()
            seen.update(kw)
            return {"status": "ok",
                    "response": {"data": {"statuses": [{"resting": {"oid": 7}}]}}}

    with pytest.raises(RoundError, match="szDecimals"):
        hl.place_order(FakeExchange(), symbol="BTC", is_buy=False,
                       size=Decimal("0.5"), limit_price=Decimal("47235"),
                       trigger_price=Decimal("47235.02"), reduce_only=True)
    assert seen == {}                                    # the SDK was never called

    hl.place_order(FakeExchange(), symbol="BTC", is_buy=False, size=Decimal("0.5"),
                   limit_price=Decimal("47235"), trigger_price=Decimal("47235.02"),
                   reduce_only=True, sz_decimals=5)
    trigger_px = seen["order_type"]["trigger"]["triggerPx"]
    # a SELL trigger ceils (exit no later than intended): 47235.06 -> 47236
    assert trigger_px == 47236.0 and isinstance(trigger_px, float)


async def test_a_filled_ack_without_avg_price_still_records_a_fill(pool):
    """Finding 13: never silently drop a fill because the ack omitted a price."""
    _run_id, intent = await seed_run(pool, notional="500")
    res = await execute_approved(pool, intent.intent_id, venue=FakeVenue(no_price=True))
    assert res.state == "filled"
    fill = await pool.fetchrow("SELECT price, size FROM fills WHERE order_id=$1",
                               res.order_id)
    assert fill is not None and Decimal(fill["size"]) == 5
    assert Decimal(fill["price"]) == Decimal("100")   # the price we sent
    assert Decimal((await pool.fetchrow(
        "SELECT size FROM positions WHERE network=$1 AND symbol='BTC'", NET))["size"]) == 5


def test_credentials_repr_never_contains_the_key():
    """Finding 11: this object lands in tracebacks and error strings."""
    key = "0x" + "ab" * 32
    creds = venue_mod.Credentials("testnet", "0x" + "22" * 20, key, "https://x")
    for text in (repr(creds), str(creds), f"{creds!r}"):
        assert key not in text and "abababab" not in text
        assert "api_wallet_key" not in text
    assert "0x" + "22" * 20 in repr(creds)            # the address may be shown


async def test_ack_timestamp_is_taken_after_the_venue_round_trip(monkeypatch):
    """Finding 5: latency must include the venue call, not just local work."""
    import time

    seen = {}

    def slow_place(*_a, **_k):
        time.sleep(0.05)
        seen["done"] = datetime.now(tz=UTC)
        return {"accepted": True, "oid": "1", "filled": "0", "avg_price": None,
                "resting": True, "error": None}

    monkeypatch.setattr(venue_mod.hl, "place_order", slow_place)
    creds = venue_mod.Credentials("testnet", MASTER, KEY, "https://x")
    v = venue_mod.HyperliquidVenue(creds, read_only=False, exchange=object(),
                                   info=FakeInfo({MASTER: {"role": "user"},
                                                  SIGNER: {"role": "agent",
                                                           "data": {"user": MASTER}}}))
    ack = await v.submit(VenueOrder(network="testnet", symbol="BTC", side="buy",
                                    size=Decimal("1"), price=Decimal("100"),
                                    order_type="limit", cloid="0x1"))
    assert ack.ack_ts >= seen["done"]


async def test_load_intent_tiebreaks_same_timestamp_on_id(pool):
    """Finding 12: two artifacts in one transaction share created_at; id decides."""
    at = await seed_market(pool)
    run_id = await insert_run(pool, as_of=at, symbol="BTC", network=NET,
                              model_profile="test")
    base = mk_intent(run_id=run_id, as_of=at, notional_usd=Decimal("500"))
    edited = base.model_copy(update={"intent_id": uuid4(), "notional_usd": Decimal("300")})
    for stage, artifact in (("intent", base), ("intent_edited", edited)):
        await insert_agent_output(pool, run_id, role="trader", stage=stage, model="test",
                                  content=artifact.model_dump(), usage=Usage())
    await pool.execute(
        "UPDATE agent_outputs SET created_at='2026-01-01T00:00:00Z' WHERE run_id=$1",
        run_id)
    # ids are random uuids, so pin them: the edited artifact must win on `id DESC`
    # even though it was inserted second (heap order would return the base intent).
    await pool.execute(
        "UPDATE agent_outputs SET id='00000000-0000-0000-0000-000000000001' "
        "WHERE run_id=$1 AND stage='intent'", run_id)
    await pool.execute(
        "UPDATE agent_outputs SET id='00000000-0000-0000-0000-000000000002' "
        "WHERE run_id=$1 AND stage='intent_edited'", run_id)
    got = await approvals.load_intent(pool, run_id)
    assert got.intent_id == edited.intent_id
    assert got.notional_usd == Decimal("300")
    assert (await approvals.load_intent(pool, run_id)).intent_id == edited.intent_id


def test_kill_and_approval_routes_require_the_operator_password(monkeypatch):
    """Finding 3: no write route is reachable without the operator header."""
    from fastapi.routing import APIRoute
    from fastapi.testclient import TestClient

    from app import api as api_mod
    from app.exec.api import require_operator

    writes = [r for r in api_mod.app.routes if isinstance(r, APIRoute)
              and r.methods & {"POST", "PUT", "PATCH", "DELETE"}]
    assert writes
    for r in writes:
        assert require_operator in [d.call for d in r.dependant.dependencies], r.path

    monkeypatch.setattr(settings, "operator_password", "")
    client = TestClient(api_mod.app)   # no lifespan: auth is checked before the pool
    body = {"engage": False, "reason": "test"}
    assert client.post("/api/kill-switch", json=body).status_code == 503
    assert client.post(f"/api/approvals/{uuid4()}/decide",
                       json={"action": "reject"}).status_code == 503

    monkeypatch.setattr(settings, "operator_password", "secret")
    assert client.post("/api/kill-switch", json=body).status_code == 401
    assert client.post("/api/kill-switch", json=body,
                       headers={"x-operator-password": "wrong"}).status_code == 401
    assert client.post(f"/api/approvals/{uuid4()}/decide",
                       json={"action": "reject"}).status_code == 401


async def test_kill_cli_paths_still_work_without_a_password(pool, monkeypatch):
    """The header only guards HTTP: the CLI calls the functions directly."""
    monkeypatch.setattr(settings, "operator_password", "")
    await kill.engage(pool, NET, actor="operator", reason="cli halt")
    assert await kill.is_engaged(pool, NET) is True
    await kill.re_arm(pool, NET, actor="operator", reason="cli re-arm")
    assert await kill.is_engaged(pool, NET) is False


async def test_decision_that_lands_after_the_claim_wins(pool, monkeypatch):
    """Finding 9: the claim is a lease — the ticket is re-read before anything is sized."""
    _run_id, intent = await seed_run(pool)
    real_claim = approvals.claim

    async def claim_then_edit(*args, **kwargs):
        row = await real_claim(*args, **kwargs)
        await pool.execute("UPDATE approvals SET status='edited' WHERE intent_id=$1",
                           intent.intent_id)
        return row

    monkeypatch.setattr(exec_runner.approvals, "claim", claim_then_edit)
    res = await execute_approved(pool, intent.intent_id)
    assert res.status == "refused" and "ticket_changed_after_claim" in res.reason
    assert await pool.fetchval("SELECT count(*) FROM orders") == 0


# --- second independent review: fills, expiry, kill ordering ----------------


async def test_ack_fills_come_from_the_venue_not_the_ack_aggregate(pool):
    """Single source: the ack is only a fallback. When the venue has per-fill tids
    for the cloid, those are what is recorded — no fabricated `<cloid>:0` row."""
    _run_id, intent = await seed_run(pool, notional="500")   # size 5
    fake = FakeVenue(venue_fills=[{"tid": "t1", "px": "100", "sz": "2", "fee": "0.1"},
                                  {"tid": "t2", "px": "100", "sz": "3", "fee": "0.2"},
                                  {"tid": "t3", "px": "100", "sz": "0", "fee": "0"}])
    res = await execute_approved(pool, intent.intent_id, venue=fake)
    assert res.state == "filled" and Decimal(res.filled_size) == 5
    ids = [r["venue_fill_id"] for r in await pool.fetch(
        "SELECT venue_fill_id FROM fills WHERE order_id=$1 ORDER BY id", res.order_id)]
    assert sorted(ids) == ["t1", "t2"]                       # real tids only
    assert Decimal((await pool.fetchrow(
        "SELECT size FROM positions WHERE network=$1 AND symbol='BTC'", NET))["size"]) == 5


async def test_partial_ack_then_fill_feed_never_double_counts(pool):
    """Blocker 1: a 40% ack fill + a 100% fill set used to read 140% filled and move
    a position nobody held. The venue's set supersedes the ack aggregate."""
    _run_id, intent = await seed_run(pool, with_ticket=False, notional="500")
    await pool.execute(
        "INSERT INTO approvals (intent_id, run_id, status) VALUES ($1,$2,'approved')",
        intent.intent_id, intent.run_id)
    # the venue has no per-fill detail at ack time: 40% of 5 fills, fallback recorded
    first = await execute_approved(pool, intent.intent_id,
                                   venue=FakeVenue(fill_size=Decimal("2")))
    assert first.state == "partially_filled"
    cloid = om.derive_cloid(intent.intent_id, "entry", 0)
    assert await pool.fetchval(
        "SELECT count(*) FROM fills WHERE order_id=$1 AND venue_fill_id LIKE $2",
        first.order_id, f"{cloid}:%") == 1
    assert Decimal((await pool.fetchrow(
        "SELECT size FROM positions WHERE network=$1 AND symbol='BTC'", NET))["size"]) == 2

    # the fills feed catches up with the whole order, split 1 + 4 (nothing here
    # matches the 2.0 aggregate by size, so a tolerance match alone would miss it)
    later = FakeVenue(venue_status="filled",
                      venue_fills=[{"tid": "a1", "px": "100", "sz": "1", "fee": "0.1"},
                                   {"tid": "a2", "px": "101", "sz": "4", "fee": "0.2"}])
    out = await exec_runner.ingest_order(pool, first.order_id, venue=later)
    assert out.state == "filled"
    assert Decimal(await pool.fetchval("SELECT filled_size FROM orders WHERE id=$1",
                                       first.order_id)) == 5          # not 7
    assert Decimal((await pool.fetchrow(
        "SELECT size FROM positions WHERE network=$1 AND symbol='BTC'", NET))["size"]) == 5
    assert await pool.fetchval(
        "SELECT count(*) FROM fills WHERE order_id=$1", first.order_id) == 2
    assert await pool.fetchval(
        "SELECT count(*) FROM fills WHERE order_id=$1 AND venue_fill_id LIKE $2",
        first.order_id, f"{cloid}:%") == 0                             # aggregate gone
    stop = await pool.fetchrow(
        """SELECT size, state FROM orders
            WHERE parent_order_id=$1 AND order_role='stop'
              AND state <> ALL($2::text[])""", first.order_id, sorted(om.TERMINAL))
    assert stop is not None and Decimal(stop["size"]) == 5


async def test_ack_without_venue_fill_detail_persists_one_fallback_fill(pool):
    """Paper, or a venue that has not indexed the order yet: the ack aggregate is
    the only record, and dropping it would make the gate read flat exposure."""
    _run_id, intent = await seed_run(pool, notional="500")
    res = await execute_approved(pool, intent.intent_id, venue=FakeVenue(venue_fills=[]))
    assert res.state == "filled"
    fills = await pool.fetch(
        "SELECT venue_fill_id, size FROM fills WHERE order_id=$1", res.order_id)
    assert len(fills) == 1 and Decimal(fills[0]["size"]) == 5
    assert om.is_fabricated(fills[0]["venue_fill_id"],
                            om.derive_cloid(intent.intent_id, "entry", 0))


async def test_partial_order_that_fills_more_keeps_ingesting(pool):
    """A partially filled order that fills more is still `partially_filled`: there is
    no state move, but the size, the position and an event must still land."""
    _run_id, intent = await seed_run(pool, with_ticket=False, notional="500")
    await pool.execute(
        "INSERT INTO approvals (intent_id, run_id, status) VALUES ($1,$2,'approved')",
        intent.intent_id, intent.run_id)
    first = await execute_approved(pool, intent.intent_id,
                                   venue=FakeVenue(fill_size=Decimal("2")))
    assert first.state == "partially_filled"

    later = FakeVenue(venue_status="open",
                      venue_fills=[{"tid": "b1", "px": "100", "sz": "2", "fee": "0.1"},
                                   {"tid": "b2", "px": "100", "sz": "1", "fee": "0.1"}])
    out = await exec_runner.ingest_order(pool, first.order_id, venue=later)
    assert out.state == "partially_filled"
    assert Decimal(await pool.fetchval("SELECT filled_size FROM orders WHERE id=$1",
                                       first.order_id)) == 3
    assert Decimal((await pool.fetchrow(
        "SELECT size FROM positions WHERE network=$1 AND symbol='BTC'", NET))["size"]) == 3
    assert await pool.fetchval(
        """SELECT count(*) FROM order_events
            WHERE order_id=$1 AND reason='fill_ingested'""", first.order_id) == 1


async def test_lookup_failure_never_expires_and_keeps_the_cloid(pool):
    """Blocker 2: "couldn't ask" is not "the venue has nothing". A transient outage
    must leave the row live so the retry reuses the same cloid."""
    _run_id, intent = await seed_run(pool, with_ticket=False, notional="200")
    await pool.execute(
        "INSERT INTO approvals (intent_id, run_id, status) VALUES ($1,$2,'approved')",
        intent.intent_id, intent.run_id)
    fake = FakeVenue(timeout=True, lookup_fails=True)
    res = await execute_approved(pool, intent.intent_id, venue=fake)

    assert res.status == "deferred"
    assert res.state == "submitted" and "venue lookup failed" in res.reason
    order = await pool.fetchrow("SELECT state, cloid, attempt FROM orders")
    assert order["state"] == "submitted"                          # not expired
    # the attempt is not consumed: a retry would reuse this cloid, not issue a new one
    assert await om.next_attempt(pool, intent.intent_id, "entry", NET) == order["attempt"]
    assert await pool.fetchval(
        "SELECT count(*) FROM order_events WHERE reason='recover_deferred'") == 1
    assert await pool.fetchval(
        "SELECT count(*) FROM audit_log WHERE action='recover_deferred'") == 1
    assert await pool.fetchval(
        "SELECT count(*) FROM audit_log WHERE action='exec_expired'") == 0
    assert await pool.fetchval("SELECT count(*) FROM fills") == 0


async def test_explicit_unknown_expires_and_the_retry_takes_the_next_attempt(pool):
    """The mirror case: the venue ANSWERS that it has no order and no fills."""
    _run_id, intent = await seed_run(pool, with_ticket=False, notional="200")
    await pool.execute(
        "INSERT INTO approvals (intent_id, run_id, status) VALUES ($1,$2,'approved')",
        intent.intent_id, intent.run_id)
    first = await execute_approved(pool, intent.intent_id, venue=FakeVenue(timeout=True))
    assert first.status == "refused" and first.state == "expired"
    assert "venue confirms no order and no fills" in first.reason

    await pool.execute("UPDATE approvals SET claimed_at=NULL WHERE intent_id=$1",
                       intent.intent_id)
    second = await execute_approved(pool, intent.intent_id, venue=FakeVenue())
    assert second.status == "executed" and second.state == "filled"
    rows = await pool.fetch(
        """SELECT attempt, cloid, state FROM orders
            WHERE intent_id=$1 AND order_role='entry' ORDER BY attempt""", intent.intent_id)
    assert [r["attempt"] for r in rows] == [0, 1]
    assert rows[0]["cloid"] != rows[1]["cloid"]
    assert [r["state"] for r in rows] == ["expired", "filled"]



async def test_kill_cancel_ingests_the_partial_fill_before_cancelling(pool, monkeypatch):
    """Blocker 3: cancelling before ingesting orphans a partial fill and the local
    position understates the venue until a later reconcile."""
    _run_id, intent = await seed_run(pool, with_ticket=False, notional="500")
    await pool.execute(
        "INSERT INTO approvals (intent_id, run_id, status) VALUES ($1,$2,'approved')",
        intent.intent_id, intent.run_id)
    first = await execute_approved(pool, intent.intent_id,
                                   venue=FakeVenue(fill_size=Decimal("2")))
    assert first.state == "partially_filled"

    # the venue executed one more fill the executor has not seen yet
    venue = FakeVenue(venue_status="open",
                      venue_fills=[{"tid": "k1", "px": "100", "sz": "2", "fee": "0.1"},
                                   {"tid": "k2", "px": "100", "sz": "1", "fee": "0.1"}])
    monkeypatch.setattr(rec, "build_venue", lambda *a, **k: venue)
    report = await kill.engage(pool, NET, actor="operator", reason="operator halt",
                               cancel_apply=True)

    assert report["failed"] == []
    entry = await pool.fetchrow("SELECT state, filled_size FROM orders WHERE id=$1",
                                first.order_id)
    assert entry["state"] == "cancelled"                    # cancelled, after the fill
    assert Decimal(entry["filled_size"]) == 3
    pos = await pool.fetchrow("SELECT size FROM positions WHERE network=$1 AND symbol='BTC'",
                              NET)
    assert Decimal(pos["size"]) == 3                        # the fill was not orphaned
    live_stop = await pool.fetchrow(
        """SELECT size, state, reduce_only FROM orders
            WHERE parent_order_id=$1 AND order_role='stop'
              AND state <> ALL($2::text[])""", first.order_id, sorted(om.TERMINAL))
    assert live_stop is not None and Decimal(live_stop["size"]) == 3
    assert live_stop["state"] == "acknowledged" and live_stop["reduce_only"] is True
    assert await pool.fetchval(
        "SELECT count(*) FROM orders WHERE state IN ('submitted','acknowledged',"
        "'partially_filled') AND order_role='entry'") == 0



# --- the cloid's SDK boundary (the live AttributeError) -----------------------


def test_sdk_cloid_is_typed_and_the_coin_reaches_cancel():
    """Live bug: `app/exec/hyperliquid.py` handed the SDK a plain `str`, and its
    signer calls `cloid.to_raw()` -> AttributeError before a byte was signed.
    Both order and cancel must hand over a `Cloid`; our string form is internal.
    """
    from hyperliquid.utils.types import Cloid

    seen: dict = {}

    class FakeExchange:
        def order(self, **kw):
            seen["order"] = kw
            return {"status": "ok",
                    "response": {"data": {"statuses": [{"resting": {"oid": 7}}]}}}

        def cancel_by_cloid(self, name, cloid):
            seen["cancel"] = (name, cloid)
            return {"status": "ok"}

    cloid = "0x" + "ab" * 16
    ex = FakeExchange()
    hl.place_order(ex, symbol="BTC", is_buy=True, size=Decimal("1"),
                   limit_price=Decimal("100"), cloid=cloid)
    hl.cancel_by_cloid(ex, "BTC", cloid)

    sent = seen["order"]["cloid"]
    assert isinstance(sent, Cloid), type(sent)          # not a str
    assert sent.to_raw() == cloid                       # round-trips unchanged
    name, cancel_cloid = seen["cancel"]
    assert name == "BTC"                                # the SDK resolves this to an asset
    assert isinstance(cancel_cloid, Cloid), type(cancel_cloid)
    assert cancel_cloid.to_raw() == cloid
    # the bug class itself: the SDK's signer does dict["cloid"].to_raw(), and the
    # internal string form has no such method — which is why the wrap must exist.
    with pytest.raises(AttributeError):
        {"cloid": cloid}["cloid"].to_raw()


async def test_unexpected_submit_exception_defers_and_never_terminalises(pool):
    """The live AttributeError escaped `except (TimeoutError, OSError, VenueError)`
    and stranded the row `submitted` with no audit entry. Every submit failure now
    takes the conservative path: nothing terminal, nothing claimed, a record left.
    """
    _run_id, intent = await seed_run(pool, with_ticket=False, notional="200")
    await pool.execute(
        "INSERT INTO approvals (intent_id, run_id, status) VALUES ($1,$2,'approved')",
        intent.intent_id, intent.run_id)
    fake = FakeVenue(submit_error=AttributeError("'str' object has no attribute 'to_raw'"))
    res = await execute_approved(pool, intent.intent_id, venue=fake)

    assert res.status == "deferred" and res.state == "submitted", res
    assert "AttributeError" in res.reason
    order = await pool.fetchrow("SELECT state, cloid, attempt FROM orders")
    assert order["state"] == "submitted"                # never terminalised by a local bug
    # the attempt is not consumed: a retry reuses this cloid, it never re-issues one
    assert await om.next_attempt(pool, intent.intent_id, "entry", NET) == order["attempt"]
    assert await pool.fetchval("SELECT count(*) FROM fills") == 0
    assert await pool.fetchval(
        "SELECT count(*) FROM order_events WHERE reason='recover_deferred'") == 1
    assert await pool.fetchval(
        "SELECT count(*) FROM audit_log WHERE action='exec_deferred' "
        "AND payload->>'error'='AttributeError'") == 1
    assert await pool.fetchval(
        "SELECT count(*) FROM audit_log WHERE action='exec_expired'") == 0
    assert fake.submits == []                           # the venue got no order


# --- live defects: the wire numerics, reduce-only, and the lying ack ---------


def test_sdk_wire_accepts_every_numeric_we_hand_it():
    """Live bug: `triggerPx` reached the SDK as a `str` and `float_to_wire` does
    `f"{x:.8f}"` -> `ValueError: Unknown format code 'f' for object of type 'str'`,
    so the protective stop never reached the venue. Every numeric is a float now,
    proven through the SDK's own wire path (not a mock of it)."""
    from hyperliquid.utils.signing import order_request_to_order_wire

    seen: dict = {}

    class FakeExchange:
        def order(self, **kw):
            seen.clear()
            seen.update(kw)
            return {"status": "ok",
                    "response": {"data": {"statuses": [{"resting": {"oid": 7}}]}}}

    def wire_of(asset: int = 3) -> dict:
        return order_request_to_order_wire(
            {"coin": "BTC", "is_buy": seen["is_buy"], "sz": seen["sz"],
             "limit_px": seen["limit_px"], "order_type": seen["order_type"],
             "reduce_only": seen["reduce_only"], "cloid": seen["cloid"]}, asset=asset)

    cloid = "0x" + "ab" * 16
    ex = FakeExchange()
    hl.place_order(ex, symbol="BTC", is_buy=False, size=Decimal("0.00103"),
                   limit_price=Decimal("47654.6"), trigger_price=Decimal("47000.5"),
                   reduce_only=True, cloid=cloid, sz_decimals=5)
    trigger = seen["order_type"]["trigger"]
    assert not isinstance(trigger["triggerPx"], str)          # the exact bug
    assert isinstance(trigger["triggerPx"], float)
    assert isinstance(seen["sz"], float) and isinstance(seen["limit_px"], float)

    wire = wire_of()                                          # raises if any str is back
    # 5 sig figs then (6 - szDecimals) decimals: BTC's one decimal, trimmed on the wire
    # a real, formatted price: 47000.5 is a SELL trigger, so it ceils
    assert wire["t"]["trigger"]["triggerPx"] == "47001"
    assert wire["t"]["trigger"]["isMarket"] is True and wire["t"]["trigger"]["tpsl"] == "sl"
    assert wire["p"] == "47654.6" and wire["s"] == "0.00103"
    assert wire["r"] is True and wire["b"] is False and wire["a"] == 3

    # the plain limit branch the market IOC entries take
    hl.place_order(FakeExchange(), symbol="BTC", is_buy=True, size=Decimal("0.0105"),
                   limit_price=Decimal("47654.6"), tif="Ioc", cloid=cloid)
    wire = wire_of()
    assert wire["t"] == {"limit": {"tif": "Ioc"}} and wire["s"] == "0.0105"
    # the bug class itself: a str in a numeric field IS a ValueError, not a retry
    with pytest.raises(ValueError):
        order_request_to_order_wire(
            {"coin": "BTC", "is_buy": True, "sz": 1.0, "limit_px": "47000.5",
             "order_type": {"limit": {"tif": "Gtc"}}, "reduce_only": False,
             "cloid": None}, asset=3)


async def test_a_close_all_sends_the_whole_position_not_a_shaved_fraction(pool):
    """Live dust: a flatten was sized `floor(notional / price)` from a notional
    rounded to cents, so a 0.0081 position went out as 0.0080 and kept a lot."""
    await pool.execute(
        """INSERT INTO positions (network, symbol, size, entry_price, mark_price)
           VALUES ($1,'ETH',0.0081,1500,1500)""", NET)
    _run_id, intent = await seed_run(pool, symbol="ETH", notional="12.15", side="sell",
                                     reduce_only=True, price="1510")   # mark drifted up
    venue = FakeVenue(sz_decimals=4, no_price=True)
    res = await execute_approved(pool, intent.intent_id, venue=venue)
    assert res.status == "executed", res.reason
    assert venue.submits[0].size == Decimal("0.0081")       # not floor(12.15/1510)
    assert await pool.fetchval(
        "SELECT size FROM positions WHERE network=$1 AND symbol='ETH'", NET) == 0


async def test_a_partial_cut_is_sized_from_the_position_fraction_not_the_mark(pool):
    """Live: a 0.38 partial cut went out as 0.18 because it was sized
    `floor(notional / gate_mark)` and the gate mark had drifted above the position's
    own mark. A cut is `floor(abs(pos) * fraction)` — dimensionless against the
    position mark the notional came from — so no lot is shaved."""
    await pool.execute(
        """INSERT INTO positions (network, symbol, size, entry_price, mark_price)
           VALUES ($1,'SOL',0.38,150,150)""", NET)
    _run_id, intent = await seed_run(pool, symbol="SOL", notional="28.50", side="sell",
                                     reduce_only=True, price="156")   # +4% drift
    venue = FakeVenue(sz_decimals=2, no_price=True)
    res = await execute_approved(pool, intent.intent_id, venue=venue)
    assert res.status == "executed", res.reason
    assert venue.submits[0].size == Decimal("0.19")      # not floor(28.50 / 156) = 0.18
    assert await pool.fetchval(
        "SELECT size FROM positions WHERE network=$1 AND symbol='SOL'", NET) == Decimal("0.19")

    await pool.execute(
        """INSERT INTO positions (network, symbol, size, entry_price, mark_price)
           VALUES ($1,'BTC',0.00103,48000,48000)""", NET)
    _rid, btc = await seed_run(pool, symbol="BTC", notional="24.72", side="sell",
                               reduce_only=True, price="48600")      # +1.25% drift
    venue = FakeVenue(sz_decimals=5, no_price=True)
    res = await execute_approved(pool, btc.intent_id, venue=venue)
    assert res.status == "executed", res.reason
    assert venue.submits[0].size == Decimal("0.00051")   # not floor(24.72 / 48600)


async def test_a_close_all_is_still_the_whole_position_at_a_drifted_mark(pool):
    await pool.execute(
        """INSERT INTO positions (network, symbol, size, entry_price, mark_price)
           VALUES ($1,'SOL',0.38,150,150)""", NET)
    _run_id, intent = await seed_run(pool, symbol="SOL", notional="59.28", side="sell",
                                     reduce_only=True, price="156")
    venue = FakeVenue(sz_decimals=2, no_price=True)
    res = await execute_approved(pool, intent.intent_id, venue=venue)
    assert res.status == "executed", res.reason
    assert venue.submits[0].size == Decimal("0.38")
    assert await pool.fetchval(
        "SELECT size FROM positions WHERE network=$1 AND symbol='SOL'", NET) == 0


async def test_two_half_cuts_then_a_close_all_leaves_no_lot_behind(pool):
    """The live sequence: 0.0161 -> 0.0081 -> 0.0041, and the last close sat below the
    venue minimum. The first half cut is a real order; the second is now refused by
    the gate (the venue enforces $10 on a PARTIAL close), so the only way out is the
    close-all, and it must flatten exactly."""
    from app.chat import confirm as chat_confirm

    await pool.execute(
        """INSERT INTO positions (network, symbol, size, entry_price, mark_price)
           VALUES ($1,'ETH',0.0161,1500,1500)""", NET)
    venue = FakeVenue(sz_decimals=4, no_price=True)
    for fraction, outcome in (("0.5", "ok"), ("0.5", "rejected_by_gate"),
                              ("1", "ok")):
        card = await chat_confirm.summary(
            pool, "cut_position", {"symbol": "ETH", "fraction": fraction}, network=NET)
        if outcome == "rejected_by_gate":
            run_id = await insert_run(pool, as_of=datetime.now(tz=UTC), symbol="ETH",
                                      network=NET, model_profile="test")
            intent = mk_intent(run_id=run_id, as_of=datetime.now(tz=UTC), symbol="ETH",
                               notional_usd=Decimal(card["notional_estimate_usd"]),
                               side="sell", reduce_only=True, price="1510")
            await insert_agent_output(pool, run_id, role="trader", stage="intent",
                                      model="test", content=intent.model_dump(),
                                      usage=Usage())
            verdict = await gate(pool, intent)
            assert verdict.verdict == "reject"
            assert "below venue minimum for a partial close" in " ".join(verdict.reasons)
            continue
        _run_id, intent = await seed_run(
            pool, symbol="ETH", notional=card["notional_estimate_usd"], side="sell",
            reduce_only=True, price="1510")     # seed_run asserts the gate passes
        res = await execute_approved(pool, intent.intent_id, venue=venue)
        assert res.status == "executed", (fraction, res.reason)
        assert res.state == "filled", (fraction, res.state)

    # the half cut sends the lot asked for (0.0080, not a shaved 0.0079) and the
    # close-all sends the whole remainder — no lot left behind
    assert [s.size for s in venue.submits] == [Decimal("0.0080"), Decimal("0.0081")]
    assert await pool.fetchval(
        "SELECT size FROM positions WHERE network=$1 AND symbol='ETH'", NET) == 0


async def test_a_reduce_only_row_is_a_close_and_an_opening_row_is_an_entry(pool):
    """Live: a filled 50% cut (oid 67084383301) was stored `order_role='entry'`, but
    CONTRACTS names three roles: entry | stop | close. The role is the intent's, and
    only `entry` rows consume the one-live-entry slot."""
    await pool.execute(
        """INSERT INTO positions (network, symbol, size, entry_price, mark_price)
           VALUES ($1,'ETH',0.0161,1500,1500)""", NET)
    venue = FakeVenue(sz_decimals=4, no_price=True)
    _run_id, close = await seed_run(pool, symbol="ETH", notional="12.08",  # a 50% cut
                                    side="sell", reduce_only=True, price="1500")
    res = await execute_approved(pool, close.intent_id, venue=venue)
    assert res.status == "executed", res.reason
    assert res.state == "filled", res.state
    assert await pool.fetchval(
        "SELECT order_role FROM orders WHERE intent_id=$1", close.intent_id) == "close"
    # a close never gets a protective stop: it is already the de-risking order
    assert await pool.fetchval(
        "SELECT count(*) FROM orders WHERE intent_id=$1 AND order_role='stop'",
        close.intent_id) == 0

    _rid, entry = await seed_run(pool, symbol="ETH", notional="24", side="buy",
                                 price="1500", stop_loss=Decimal("1400"))
    res = await execute_approved(pool, entry.intent_id, venue=venue)
    assert res.status == "executed", res.reason
    rows = await pool.fetch(
        "SELECT order_role FROM orders WHERE intent_id=$1 ORDER BY order_role",
        entry.intent_id)
    assert [r["order_role"] for r in rows] == ["entry", "stop"]

    # The partial unique index is `order_role='entry'` only, so a live close row on a
    # fresh intent leaves the entry slot free — while a second live entry still loses.
    _rid, fresh = await seed_run(pool, with_ticket=False)
    kw = dict(intent_id=fresh.intent_id, run_id=_rid, network=NET, symbol="BTC",
              side="buy", order_type="market", tif="Ioc", size=Decimal("0.01"),
              price=Decimal("100"), leverage=Decimal("2"), stop_price=Decimal("98"),
              take_profit=None, gate_verdict_id=None, mark_ts=None)
    async with pool.acquire() as conn:
        await om.insert_order(conn, reduce_only=True, cloid="0xc1",
                              order_role="close", **kw)
        await om.insert_order(conn, reduce_only=False, cloid="0xe1",
                              order_role="entry", **kw)
        with pytest.raises(om.DuplicateOrder):
            await om.insert_order(conn, reduce_only=False, cloid="0xe2",
                                  order_role="entry", **kw)
    # a live close row must not push the entry onto a retry attempt either
    assert await om.next_attempt(pool, fresh.intent_id, "entry", NET) == 0


async def test_reduce_only_reaches_the_venue_bound_order(pool):
    """Live bug: `_venue_order` dropped `reduce_only`, so a close would reach the
    venue as an ordinary order that can open (and flip) a position while the row
    said True."""
    at = await seed_market(pool)
    await pool.execute(
        "INSERT INTO positions (network, symbol, size, entry_price) VALUES ($1,'BTC',5,100)",
        NET)                                                 # an open long to reduce
    run_id = await insert_run(pool, as_of=at, symbol="BTC", network=NET,
                              model_profile="test")
    intent = mk_intent(run_id=run_id, as_of=at, notional_usd=Decimal("500"),
                       side="sell", reduce_only=True)
    await insert_agent_output(pool, run_id, role="trader", stage="intent", model="test",
                              content=intent.model_dump(), usage=Usage())
    await insert_decision(pool, run_id, intent_id=intent.intent_id, approved=True,
                          action="approve", final_notional=Decimal("500"),
                          reasons=["test decision"])
    verdict = await gate(pool, intent)
    assert verdict.verdict == "pass", [c.reason for c in verdict.checks if not c.ok]
    await approvals.create_pending(pool, verdict)
    await approvals.decide(pool, intent.intent_id, action="approve")

    reducing = FakeVenue()
    res = await execute_approved(pool, intent.intent_id, venue=reducing)
    assert res.status == "executed"
    assert reducing.submits[0].reduce_only is True            # the venue saw a reduce
    assert reducing.submits[0].leverage is None               # a close never sets leverage
    assert await pool.fetchval("SELECT reduce_only FROM orders WHERE id=$1",
                               res.order_id) is True            # and so does the row
    assert await pool.fetchval("SELECT count(*) FROM orders WHERE order_role='stop'") == 0

    # an opening entry carries False, not None, and its leverage for the venue to set
    _rid, entry = await seed_run(pool, notional="500")
    opening = FakeVenue()
    await execute_approved(pool, entry.intent_id, venue=opening)
    assert opening.submits[0].reduce_only is False
    assert opening.submits[0].leverage == entry.leverage


async def test_a_fill_ack_the_venue_denies_is_never_written(pool):
    """Live: a testnet IOC was acked filled (0.00103 @ 48039, oid 67013608828); 90s
    later the venue answered `unknownOid`, zero fills, account value unchanged. That
    ack must never become a fill or a position the gate sizes against."""
    _run_id, intent = await seed_run(pool, with_ticket=False, notional="500")
    await pool.execute(
        "INSERT INTO approvals (intent_id, run_id, status) VALUES ($1,$2,'approved')",
        intent.intent_id, intent.run_id)
    fake = FakeVenue(verify_ack=True)          # ack filled; venue has no oid, no fills
    res = await execute_approved(pool, intent.intent_id, venue=fake)

    assert res.status == "deferred" and res.state == "submitted", res
    order = await pool.fetchrow("SELECT state, filled_size FROM orders WHERE id=$1",
                                res.order_id)
    assert order["state"] == "submitted"                  # non-terminal, recoverable
    assert Decimal(order["filled_size"]) == 0
    assert await pool.fetchval("SELECT count(*) FROM fills") == 0
    assert await pool.fetchval("SELECT count(*) FROM positions") == 0
    assert await pool.fetchval("SELECT count(*) FROM latency_samples") == 0
    assert await pool.fetchval(
        "SELECT count(*) FROM order_events WHERE reason='ack_unverified'") == 1
    audited = await pool.fetchrow(
        """SELECT payload->'ack'->>'filled' AS claimed,
                  payload->'venue'->>'order_status' AS answer
             FROM audit_log WHERE action='exec_unverified'""")
    assert audited is not None
    assert Decimal(audited["claimed"]) == 5                # the claim, on record
    assert audited["answer"] is None                      # the venue's contradiction
    # nothing was armed: no position, so no protective stop either
    assert await pool.fetchval("SELECT count(*) FROM orders WHERE order_role='stop'") == 0
    # the attempt is not consumed: a retry reuses this cloid
    assert await om.next_attempt(pool, intent.intent_id, "entry", NET) == 0


async def test_a_fill_ack_the_venue_confirms_is_still_recorded(pool):
    """The mirror case: the venue knows the order but has no per-fill detail yet, so
    the ack aggregate stands in as before — the gate never reads flat exposure."""
    _run_id, intent = await seed_run(pool, notional="500")
    fake = FakeVenue(verify_ack=True, venue_has_order=True, venue_status="filled")
    res = await execute_approved(pool, intent.intent_id, venue=fake)
    assert res.status == "executed" and res.state == "filled"
    assert await pool.fetchval("SELECT count(*) FROM fills WHERE order_id=$1",
                               res.order_id) == 1
    assert Decimal((await pool.fetchrow(
        "SELECT size FROM positions WHERE network=$1 AND symbol='BTC'", NET))["size"]) == 5
    assert await pool.fetchval("SELECT count(*) FROM audit_log "
                               "WHERE action='exec_unverified'") == 0


# --- the operator resolution path (explicit, audited, local only) -----------


async def test_operator_resolution_expires_a_phantom_order_and_its_stuck_stop(pool):
    """The live shape: a `filled` row whose only fill is the fabricated ack aggregate
    (position = the phantom), plus a stuck stop row the venue never got."""
    _run_id, intent = await seed_run(pool, notional="500")
    res = await execute_approved(pool, intent.intent_id)       # paper: fills @100
    assert res.state == "filled" and res.stop_order_id is not None
    assert Decimal((await pool.fetchrow(
        "SELECT size FROM positions WHERE network=$1 AND symbol='BTC'", NET))["size"]) == \
        Decimal("4.99500")

    out = await rec.resolve_order(pool, res.order_id, state="expired",
                                  reason="venue_unknown_after_ack")
    assert out["from_state"] == "filled" and out["state"] == "expired"
    assert Decimal(out["filled_size_before"]) == Decimal("4.99500")
    assert Decimal(out["filled_size_after"]) == 0 and out["fills_remaining"] == 0
    assert Decimal(out["position_after"]) == 0
    order = await pool.fetchrow("SELECT state, filled_size FROM orders WHERE id=$1",
                                res.order_id)
    assert order["state"] == "expired" and Decimal(order["filled_size"]) == 0
    assert Decimal((await pool.fetchrow(
        "SELECT size FROM positions WHERE network=$1 AND symbol='BTC'", NET))["size"]) == 0
    assert await pool.fetchval("SELECT count(*) FROM fills") == 0

    ev = await pool.fetchrow(
        "SELECT from_state, to_state, reason FROM order_events "
        "WHERE order_id=$1 ORDER BY id DESC LIMIT 1", res.order_id)
    assert (ev["from_state"], ev["to_state"], ev["reason"]) == (
        "filled", "expired", "venue_unknown_after_ack")
    assert await pool.fetchval(
        "SELECT count(*) FROM audit_log WHERE action='order_resolved' AND order_id=$1",
        res.order_id) == 1

    # the stuck stop row (submitted, never acked) takes the same audited path
    stuck = await rec.resolve_order(pool, res.stop_order_id, state="expired",
                                    reason="venue_unknown_after_ack")
    assert stuck["from_state"] == "acknowledged" and stuck["state"] == "expired"
    assert stuck["fills_remaining"] == 0 and Decimal(stuck["position_after"]) == 0

    # a terminal row is never re-resolved, and a silent resolution is refused
    with pytest.raises(om.IllegalTransition):
        await rec.resolve_order(pool, res.order_id, state="expired", reason="again")
    with pytest.raises(ValueError):
        await rec.resolve_order(pool, res.order_id, state="cancelled", reason="")
    with pytest.raises(ValueError):
        await rec.resolve_order(pool, res.order_id, state="filled", reason="nope")


async def test_operator_resolution_keeps_venue_fills_and_never_flips_the_position(pool):
    """Only fabricated `<cloid>:N` rows are removed (a venue tid is the record), and
    the reversal is clamped to the position actually held."""
    cloid = "0xphantom0000000000000000000000ff"
    async with pool.acquire() as conn:
        order_id = await conn.fetchval(
            """INSERT INTO orders (intent_id, network, venue, symbol, side, order_type,
                                   tif, size, price, cloid, state, order_role, filled_size)
               VALUES (gen_random_uuid(),$1,'hyperliquid','BTC','buy','market','Gtc',
                       3,100,$2,'filled','entry',3) RETURNING id""", NET, cloid)
        await om.apply_fill(conn, order_id=order_id, network=NET, symbol="BTC",
                            side="buy", price=Decimal("100"), size=Decimal("1"),
                            fee_usd=Decimal(0), venue_fill_id="tid-keep")
        await om.apply_fill(conn, order_id=order_id, network=NET, symbol="BTC",
                            side="buy", price=Decimal("100"), size=Decimal("2"),
                            fee_usd=Decimal(0), venue_fill_id=f"{cloid}:0")
    # the position is smaller than the fabricated size: reversing it in full would
    # open a short nobody holds
    await pool.execute("UPDATE positions SET size=0.5 WHERE network=$1 AND symbol='BTC'",
                       NET)

    out = await rec.resolve_order(pool, order_id, state="expired",
                                  reason="venue_unknown_after_ack")
    assert out["fills_remaining"] == 1 and Decimal(out["filled_size_after"]) == 1
    ids = [r["venue_fill_id"] for r in await pool.fetch(
        "SELECT venue_fill_id FROM fills WHERE order_id=$1", order_id)]
    assert ids == ["tid-keep"]                      # a venue tid is never deleted
    pos = await pool.fetchrow("SELECT size FROM positions WHERE network=$1 AND symbol='BTC'",
                              NET)
    assert Decimal(pos["size"]) == 0                # clamped: 0.5 reversed, never -1.5


# --- account identity guard: an agent address in ACCOUNT_ADDRESS is a phantom ---
# Confirmed testnet failure: the config named the API agent, so every `/info` read
# was empty (unknownOid, 0 fills, 0 open orders) while the agent's signed orders
# executed on the master and left a real position. The build must fail closed.


def test_build_refuses_an_api_agent_as_the_account_address():
    info = FakeInfo({AGENT: {"role": "agent", "data": {"user": MASTER}}})
    with pytest.raises(VenueError, match="API agent"):
        _hl_venue(info, account=AGENT)


def test_build_accepts_a_master_account_and_its_agent_signer():
    info = FakeInfo(MASTER_AND_AGENT)
    v = _hl_venue(info)
    assert v._identity_checked
    # cached per instance: a second call asks the venue nothing
    roles = sum(1 for _p, b in info.calls if b.get("type") == "userRole")
    v._ensure_identity()
    assert sum(1 for _p, b in info.calls if b.get("type") == "userRole") == roles


def test_build_accepts_the_master_signing_for_itself():
    info = FakeInfo({SIGNER: {"role": "user"}})
    venue_mod.verify_identity(info, SIGNER, KEY)          # no raise
    assert [b["type"] for _p, b in info.calls] == ["userRole"]


def test_build_refuses_a_signer_agent_of_a_different_master():
    info = FakeInfo({MASTER: {"role": "user"},
                     SIGNER: {"role": "agent", "data": {"user": "0x" + "de" * 20}}})
    with pytest.raises(VenueError, match="not an API agent"):
        _hl_venue(info)


def test_build_refuses_an_unknown_signer():
    info = FakeInfo({MASTER: {"role": "user"}})          # signer has no userRole
    with pytest.raises(VenueError, match="not an API agent"):
        _hl_venue(info)


def test_build_refuses_when_userrole_lookup_errors():
    with pytest.raises(VenueError, match="userRole"):
        _hl_venue(FakeInfo(MASTER_AND_AGENT, role_error=True))


def test_build_venue_fails_closed_on_the_env_override_and_passes_the_master(
        monkeypatch):
    monkeypatch.delenv("HL_MAINNET_API_WALLET_KEY", raising=False)
    monkeypatch.setenv("HL_TESTNET_API_WALLET_KEY", KEY)
    monkeypatch.setenv("HL_TESTNET_ACCOUNT_ADDRESS", AGENT)
    monkeypatch.setattr(hl, "make_info",
                        lambda _url: FakeInfo({AGENT: {"role": "agent",
                                                       "data": {"user": MASTER}}}))
    with pytest.raises(VenueError, match="master account address"):
        venue_mod.build_venue("testnet", read_only=True)

    monkeypatch.setenv("HL_TESTNET_ACCOUNT_ADDRESS", MASTER)
    monkeypatch.setattr(hl, "make_info", lambda _url: FakeInfo(MASTER_AND_AGENT))
    monkeypatch.setattr(hl, "make_exchange",
                        lambda *_a, **_k: pytest.fail("a read-only build signs nothing"))
    v = venue_mod.build_venue("testnet", read_only=True)
    assert v.read_only and v._identity_checked


async def test_every_read_asks_the_master_and_never_the_signer():
    info = FakeInfo(MASTER_AND_AGENT)
    v = _hl_venue(info)
    await v.open_orders()
    await v.positions()
    assert (await v.account())["withdrawable"] == "500"
    assert hl.parse_order_status(await v.order_status_by_cloid("0xabc"))["oid"] == 42
    assert await v.fills_by_cloid("0xabc") == [{"oid": 42, "tid": 7}]

    reads = [(n, b) for n, b in info.calls
             if not (n == "/info" and b.get("type") == "userRole")]
    assert {n for n, _b in reads} == {"/info", "open_orders", "user_state", "user_fills"}
    for name, body in reads:
        assert body.get("address", body.get("user")) == MASTER, (name, body)
        assert SIGNER.lower() not in json.dumps(body), (name, body)


async def test_order_status_names_the_default_dex_explicitly():
    """SDK 0.24.1 predates the upstream `dex` fix (#253): without it the venue
    answers unknownOid for orders that exist."""
    info = FakeInfo(MASTER_AND_AGENT)
    await _hl_venue(info).order_status_by_cloid("0xabc")
    call = [b for _p, b in info.calls if b.get("type") == "orderStatus"][-1]
    assert call["dex"] == "" and call["user"] == MASTER


# --- orderStatus shape: the live reply nests oid/status one level deeper -----


def test_parse_order_status_accepts_the_live_nested_and_legacy_flat_shapes():
    nested = {"status": "order", "order": {
        "order": {"coin": "BTC", "oid": 67017050220, "cloid": "0xabc",
                  "origSz": "0.00103", "sz": "0.0", "limitPx": "48199.0"},
        "status": "filled", "statusTimestamp": 1}}
    flat = {"status": "order", "order": {"status": "open", "oid": 456}}
    for raw, oid, status in ((nested, 67017050220, "filled"), (flat, 456, "open")):
        parsed = hl.parse_order_status(raw)
        assert parsed["oid"] == oid and parsed["status"] == status
        assert parsed["order"]["oid"] == oid
        assert exec_runner._venue_truth(raw) == (status, str(oid))
    for raw in ({"status": "unknownOid"}, None, {}, {"status": "order"}):
        assert hl.parse_order_status(raw) is None
    assert exec_runner._venue_truth(None) == (None, None)


async def test_live_nested_filled_status_verifies_the_ack_and_places_the_stop(
        pool, monkeypatch):
    """Live: the reply nested oid/status under `order.order`, so a real fill read
    as unverifiable (`ack_unverified`) and `fills_by_cloid` found no oid. Through
    the real venue adapter a nested `filled` must verify, write the fill, move the
    position, sample latency and rest the stop."""
    filled = {"status": "order", "order": {
        "order": {"coin": "BTC", "oid": 7001, "cloid": "0xabc", "origSz": "5",
                  "sz": "5", "limitPx": "100"},
        "status": "filled", "statusTimestamp": 1}}
    info = FakeInfo(MASTER_AND_AGENT, order_status=filled, fills=[])  # no per-fill tids
    # already at the intent's leverage: this test is about the status shape, not leverage
    info.user_state = lambda _addr: {"assetPositions": [
        {"position": {"coin": "BTC", "leverage": {"type": "cross", "value": 2}}}]}
    creds = venue_mod.Credentials("testnet", MASTER, KEY, "https://x")
    v = venue_mod.HyperliquidVenue(creds, read_only=False, info=info, exchange=object())

    stop_calls: list[int | None] = []

    def fake_place(_exchange, *, symbol, is_buy, size, limit_price, tif=None,
                   trigger_price=None, reduce_only=False, cloid=None,
                   sz_decimals=None):
        if trigger_price is not None:
            stop_calls.append(sz_decimals)
            return {"accepted": True, "oid": "9002", "filled": "0", "avg_price": None,
                    "resting": True, "error": None}
        return {"accepted": True, "oid": "7001", "filled": str(size),
                "avg_price": "100", "resting": False, "error": None}

    monkeypatch.setattr(hl, "place_order", fake_place)

    _run_id, intent = await seed_run(pool, notional="500")   # leverage 2, size 5
    res = await execute_approved(pool, intent.intent_id, venue=v)

    assert res.status == "executed" and res.state == "filled", res
    assert Decimal(res.filled_size) == 5
    assert await pool.fetchval("SELECT count(*) FROM fills WHERE order_id=$1",
                               res.order_id) == 1
    assert Decimal((await pool.fetchrow(
        "SELECT size FROM positions WHERE network=$1 AND symbol='BTC'", NET))["size"]) == 5
    assert await pool.fetchval("SELECT count(*) FROM latency_samples") == 1
    stop = await pool.fetchrow(
        "SELECT size, state, reduce_only FROM orders WHERE parent_order_id=$1 "
        "AND order_role='stop'", res.order_id)
    assert stop is not None and Decimal(stop["size"]) == 5
    assert stop["state"] == "acknowledged" and stop["reduce_only"] is True
    assert stop_calls == [5]          # the adapter was told how to round the trigger
    assert await pool.fetchval(
        "SELECT count(*) FROM audit_log WHERE action='exec_unverified'") == 0


async def test_nested_resting_status_still_reads_as_open(pool):
    _run_id, limit = await seed_run(pool, notional="500")
    limit = OrderIntent.model_validate(
        {**limit.model_dump(), "order_type": "limit", "limit_price": "100"})
    await pool.execute(
        "UPDATE agent_outputs SET content=$2::jsonb WHERE run_id=$1 AND stage='intent'",
        limit.run_id, json.dumps(limit.model_dump(), default=str))
    res = await execute_approved(pool, limit.intent_id, venue=FakeVenue(ack="rest"))
    assert res.state == "acknowledged"
    later = FakeVenue(venue_status="open", status_shape="nested")   # no fills yet
    out = await exec_runner.ingest_order(pool, res.order_id, venue=later)
    assert out.status == "noop" and "venue reports open" in out.reason


# --- leverage: the venue was left at 20x while the intent said 1 ------------


async def test_opening_order_sets_the_intent_leverage_and_a_reduce_never_does(
        monkeypatch):
    info = FakeInfo(MASTER_AND_AGENT)
    creds = venue_mod.Credentials("testnet", MASTER, KEY, "https://x")
    v = venue_mod.HyperliquidVenue(creds, read_only=False, info=info, exchange=object())
    calls = []
    monkeypatch.setattr(hl, "update_leverage",
                        lambda _ex, lev, sym, is_cross=True: calls.append((lev, sym)))
    monkeypatch.setattr(hl, "place_order", lambda *_a, **_k: {
        "accepted": True, "oid": "1", "filled": "0", "avg_price": None,
        "resting": True, "error": None})

    def order(**over):
        base = dict(network="testnet", symbol="BTC", side="buy", size=Decimal("1"),
                    price=Decimal("100"), order_type="market")
        base.update(over)
        return VenueOrder(**base)

    # opening, intent leverage 1, venue flat -> default 20 cross -> update to 1
    await v.submit(order(leverage=Decimal("1")))
    assert calls == [(1, "BTC")]

    # reduce-only never touches leverage, even when it carries a value
    await v.submit(order(reduce_only=True, leverage=Decimal("5")))
    assert calls == [(1, "BTC")]

    # the venue already at 1 -> no redundant update
    info.user_state = lambda _addr: {"assetPositions": [
        {"position": {"coin": "BTC", "leverage": {"type": "cross", "value": 1}}}]}
    await v.submit(order(leverage=Decimal("1")))
    assert calls == [(1, "BTC")]


# --- third audit: a failed stop cancel, a filled stop, the venue's own totals --


class StopFillsVenue(FakeVenue):
    """A trigger the market had already crossed: the stop FILLS on submission."""

    async def submit(self, order):
        if order.trigger_price is not None:
            self.submits.append(order)
            return VenueAck(accepted=True, ack_ts=datetime.now(tz=UTC),
                            filled_size=order.size, avg_price=Decimal("95"),
                            fee_usd=Decimal("0.1"), venue_fill_id=f"{order.cloid}:0")
        return await super().submit(order)


async def _partially_filled_entry(pool, filled: str = "2"):
    """An entry that filled `filled` of 5, with its own reduce-only stop resting."""
    _run_id, intent = await seed_run(pool, with_ticket=False, notional="500")
    await pool.execute(
        "INSERT INTO approvals (intent_id, run_id, status) VALUES ($1,$2,'approved')",
        intent.intent_id, intent.run_id)
    first = await execute_approved(pool, intent.intent_id,
                                   venue=FakeVenue(fill_size=Decimal(filled)))
    assert first.state == "partially_filled"
    return first


async def test_a_refused_stop_cancel_keeps_the_live_stop_and_places_nothing(pool):
    """S1: `cancel()` returning False used to still cancel the local row and place a
    second live stop — two venue stops behind one position, one of them unrecorded."""
    first = await _partially_filled_entry(pool)
    later = FakeVenue(venue_status="filled",
                      venue_fills=[{"tid": "r1", "px": "100", "sz": "2", "fee": "0.1"},
                                   {"tid": "r2", "px": "100", "sz": "3", "fee": "0.1"}],
                      cancel_ok=False)

    out = await exec_runner.ingest_order(pool, first.order_id, venue=later)
    assert out.state == "filled"

    stops = await pool.fetch(
        """SELECT id, cloid, state, size FROM orders
            WHERE parent_order_id=$1 AND order_role='stop'""", first.order_id)
    assert len(stops) == 1                                  # no second stop placed
    assert stops[0]["state"] == "acknowledged"              # still live on the venue
    assert later.cancelled == [stops[0]["cloid"]]
    assert later.submits == []                              # place nothing
    assert await pool.fetchval(
        "SELECT count(*) FROM audit_log WHERE action='stop_cancel_failed'") == 1


async def test_a_stop_that_fills_reduces_the_position_and_writes_a_fill(pool):
    """S2: a stop ack that fills is a real exit; recording only the state left the
    local position long while the venue held nothing."""
    _run_id, intent = await seed_run(pool, notional="500")
    res = await execute_approved(pool, intent.intent_id, venue=StopFillsVenue())
    assert res.state == "filled"

    stop = await pool.fetchrow(
        """SELECT id, state, filled_size, reduce_only FROM orders
            WHERE parent_order_id=$1 AND order_role='stop'""", res.order_id)
    assert stop["state"] == "filled" and stop["reduce_only"] is True
    assert Decimal(stop["filled_size"]) == 5
    assert await pool.fetchval("SELECT count(*) FROM fills WHERE order_id=$1",
                               stop["id"]) == 1
    pos = await pool.fetchrow(
        "SELECT size FROM positions WHERE network=$1 AND symbol='BTC'", NET)
    assert Decimal(pos["size"]) == 0                        # the exit flattened the long


async def test_a_fabricated_aggregate_never_marks_a_partial_venue_fill_filled(pool):
    """S3: `max(venue_total, local filled_size)` let a locally fabricated aggregate
    mark `filled` while the venue's own fills covered part of the order."""
    first = await _partially_filled_entry(pool)
    # the ack aggregate claims the whole order locally; the venue traded part of it
    await pool.execute("UPDATE orders SET filled_size=5 WHERE id=$1", first.order_id)
    later = FakeVenue(venue_status="open",
                      venue_fills=[{"tid": "p1", "px": "100", "sz": "1.5", "fee": "0.1"}])

    out = await exec_runner.ingest_order(pool, first.order_id, venue=later)
    assert out.state == "partially_filled"                  # the venue's total decides
    assert Decimal(await pool.fetchval(
        "SELECT filled_size FROM orders WHERE id=$1", first.order_id)) == Decimal("1.5")


class CancelRacesFillVenue(FakeVenue):
    """The venue executes one more fill in the instant the cancel lands."""

    async def cancel(self, cloid: str, symbol: str = "") -> bool:
        self.venue_fills = [{"tid": "c1", "px": "100", "sz": "2", "fee": "0.1"},
                            {"tid": "c2", "px": "100", "sz": "1", "fee": "0.1"}]
        self.venue_status = "canceled"
        return await super().cancel(cloid, symbol)


async def test_kill_cancel_ingests_a_fill_that_lands_during_the_cancel(
        pool, monkeypatch):
    """S4: a fill that lands while the cancel is in flight was orphaned by the
    transition to `cancelled` (position understated the venue)."""
    first = await _partially_filled_entry(pool)
    venue = CancelRacesFillVenue()
    monkeypatch.setattr(rec, "build_venue", lambda *a, **k: venue)

    report = await kill.engage(pool, NET, actor="operator", reason="operator halt",
                               cancel_apply=True)
    assert report["failed"] == []
    entry = await pool.fetchrow("SELECT state, filled_size FROM orders WHERE id=$1",
                                first.order_id)
    assert entry["state"] == "cancelled"
    assert Decimal(entry["filled_size"]) == 3               # the late fill landed
    pos = await pool.fetchrow(
        "SELECT size FROM positions WHERE network=$1 AND symbol='BTC'", NET)
    assert Decimal(pos["size"]) == 3


async def test_mainnet_cancel_pass_refuses_without_an_unlock(pool, monkeypatch):
    """S5: `--apply` built a writable venue for mainnet with no unlock window."""
    built = []
    monkeypatch.setattr(rec, "build_venue",
                        lambda *a, **k: built.append(k) or FakeVenue())
    with pytest.raises(VenueError, match="mainnet is locked"):
        await rec.cancel_open_orders(pool, "mainnet", apply=True)
    assert built == []                                      # no client, no venue call
    assert await unlock.is_unlocked(pool, "mainnet") is False


async def test_a_refusal_before_submit_releases_the_claim_so_an_operator_can_retry(
        pool):
    """S6: a re-gate reject stranded the approved ticket on a claimed slot: the
    retry hit `noop` forever and the operator had no way back."""
    _run_id, intent = await seed_run(pool)
    await kill.engage(pool, NET, actor="operator", reason="halt")
    res = await execute_approved(pool, intent.intent_id)
    assert res.status == "refused"

    ticket = await pool.fetchrow(
        "SELECT status, claimed_at FROM approvals WHERE intent_id=$1", intent.intent_id)
    assert ticket["status"] == "approved" and ticket["claimed_at"] is None
    assert await pool.fetchval(
        "SELECT count(*) FROM audit_log WHERE action='approval_claim_released'") == 1
    assert await pool.fetchval("SELECT count(*) FROM orders") == 0

    await kill.re_arm(pool, NET, actor="operator", reason="re-armed")
    retry = await execute_approved(pool, intent.intent_id)
    assert retry.status == "executed" and retry.state == "filled"


# --- S7: the auth path must not 500 on bytes and must throttle guesses ---------


def test_operator_auth_is_byte_safe_and_rate_limited(monkeypatch):
    from fastapi.testclient import TestClient
    from starlette.requests import Request

    from app import api as api_mod
    from app.exec import api as exec_api

    def header_request(value: bytes, ip: str = "10.0.0.7") -> Request:
        """A header byte string the way a raw ASGI server hands it over (latin-1)."""
        return Request({"type": "http", "method": "GET", "path": "/api/operator/verify",
                        "headers": [(b"x-operator-password", value)],
                        "client": (ip, 1234), "query_string": b""})

    monkeypatch.setattr(exec_api, "_attempts", {})
    # `compare_digest` on str raises TypeError for non-ASCII -> a 500 on auth.
    monkeypatch.setattr(settings, "operator_password", "sëcret")
    assert exec_api.require_operator(header_request("sëcret".encode("latin-1"))) == "operator"
    with pytest.raises(Exception) as denied:
        exec_api.require_operator(header_request("wröng".encode("latin-1")))
    assert getattr(denied.value, "status_code", None) == 401

    # the 11th attempt inside the window is refused before the password is checked
    monkeypatch.setattr(exec_api, "_attempts", {})
    client = TestClient(api_mod.app)
    codes = [client.get("/api/operator/verify",
                        headers={"x-operator-password": "wrong"}).status_code
             for _ in range(11)]
    assert codes[:10] == [401] * 10 and codes[10] == 429


# --- S8: venue rounding is side-aware at the boundary -------------------------


def test_side_aware_rounding_never_rounds_for_the_trader():
    """Half-even can round a buy limit UP (paying more than the gated price) and a
    sell/stop trigger DOWN (exiting later than intended)."""
    # BTC near 48k: the sig-fig step is a whole unit, one decimal allowed
    px = Decimal("48155.06")
    assert hl.round_price(px, 5) == Decimal("48155.0")          # half-even (old)
    assert hl.round_price_side(px, 5, side="buy") == Decimal("48155")
    assert hl.round_price_side(px, 5, side="sell") == Decimal("48156")
    # ETH near 3.5k: the sig-fig step is a tenth, two decimals
    assert hl.round_price_side(Decimal("3500.29"), 4, side="buy") == Decimal("3500.2")
    assert hl.round_price_side(Decimal("3500.21"), 4, side="sell") == Decimal("3500.3")
    # already on the tick: unchanged either way, and never a second rounding
    assert hl.round_price_side(Decimal("100"), 5, side="buy") == Decimal("100")
    assert hl.round_price_side(Decimal("100"), 5, side="sell") == Decimal("100")


async def test_a_buy_limit_goes_out_floored_not_half_even(pool):
    """The venue boundary, not just the helper: a buy limit one tick above the gated
    price must not reach the venue at the higher price."""
    _run_id, limit = await seed_run(pool, price="48155", notional="500")
    limit = OrderIntent.model_validate(
        {**limit.model_dump(), "order_type": "limit", "limit_price": "48155.06",
         "time_in_force": "Gtc"})
    await pool.execute(
        "UPDATE agent_outputs SET content=$2::jsonb WHERE run_id=$1 AND stage='intent'",
        limit.run_id, json.dumps(limit.model_dump(), default=str))
    fake = FakeVenue(ack="rest")
    res = await execute_approved(pool, limit.intent_id, venue=fake)
    assert res.state == "acknowledged", res
    sent = fake.submits[0]
    assert sent.price == Decimal("48155")            # floored, not 48155.0/48156
    assert sent.size * sent.price <= limit.notional_usd


async def test_reconcile_reports_a_fill_mismatch_and_never_overwrites(pool):
    """S9: orders and positions can agree while local `filled_size` still claims size
    the venue never traded (a fabricated ack aggregate). Fills are a third ledger."""
    await pool.execute(
        """INSERT INTO orders (intent_id, network, venue, symbol, side, order_type, tif,
                               size, price, cloid, venue_oid, state, filled_size,
                               order_role, stop_price, reduce_only)
           VALUES ($2,'testnet',$3,'BTC','buy','market','Gtc',5,100,$1,'9001','filled',
                   5,'entry',95,false)""", "0x" + "cd" * 16, uuid4(), V)
    venue = FakeVenue(user_fills=[{"oid": "9001", "sz": "2", "px": "100", "tid": "t1"}])

    out = await rec.reconcile(pool, "testnet", venue=venue)
    diffs = out["diffs"]
    assert diffs["local_only"] == [] and diffs["position_mismatch"] == []
    mismatch = diffs["fill_mismatch"]
    assert len(mismatch) == 1, mismatch
    assert mismatch[0]["local_size"] == "5" and mismatch[0]["venue_size"] == "2"
    assert mismatch[0]["oid"] == "9001" and mismatch[0]["symbol"] == "BTC"
    # report only: the local row is untouched
    assert Decimal(await pool.fetchval(
        "SELECT filled_size FROM orders WHERE network='testnet'")) == 5


async def test_reconcile_bounds_fill_window_on_both_sides(pool):
    """Old venue fills outside the 24h window must not look like mismatches against
    today's empty local window; a recent unmatched venue fill still does."""
    old_ms = int((datetime.now(tz=UTC) - timedelta(days=3)).timestamp() * 1000)
    recent_ms = int((datetime.now(tz=UTC) - timedelta(minutes=5)).timestamp() * 1000)
    old = FakeVenue(user_fills=[{"oid": "7001", "sz": "1", "px": "100", "tid": "old",
                                 "time": old_ms}])
    out = await rec.reconcile(pool, "testnet", venue=old)
    assert out["diffs"]["fill_mismatch"] == []

    recent = FakeVenue(user_fills=[{"oid": "7002", "sz": "1", "px": "100", "tid": "new",
                                    "time": recent_ms}])
    out2 = await rec.reconcile(pool, "testnet", venue=recent)
    assert len(out2["diffs"]["fill_mismatch"]) == 1
    assert out2["diffs"]["fill_mismatch"][0]["oid"] == "7002"
    assert out2["diffs"]["fill_mismatch"][0]["venue_size"] == "1"


# --- S10: the audit entry commits with the state it describes -----------------


async def test_the_audit_entry_commits_inside_the_transition_transaction(pool, monkeypatch):
    """A crash between `transition()` and a later audit write leaves a state change
    nothing recorded. The audit is written in the same transaction: if it fails, the
    move is rolled back with it."""
    async with pool.acquire() as conn:
        order_id = await om.insert_order(
            conn, intent_id=uuid4(), run_id=None, network=NET, symbol="BTC", side="buy",
            order_type="market", tif="Ioc", size=Decimal("1"), price=Decimal("100"),
            leverage=None, stop_price=None, take_profit=None, reduce_only=False,
            cloid="0x" + "ef" * 16, gate_verdict_id=None, mark_ts=None)
    entry = {"actor": "executor", "actor_type": "system", "action": "order_checked",
             "network": NET, "order_id": order_id, "payload": {"note": "test"}}
    await om.transition(pool, order_id, "checked", reason="t", audit_entry=entry)
    assert await pool.fetchval(
        "SELECT count(*) FROM audit_log WHERE action='order_checked'") == 1

    async def boom(*_a, **_k):
        raise RuntimeError("audit unavailable")

    monkeypatch.setattr(om, "audit", boom)
    with pytest.raises(RuntimeError, match="audit unavailable"):
        await om.transition(pool, order_id, "submitted", reason="t", audit_entry=entry)
    assert await pool.fetchval("SELECT state FROM orders WHERE id=$1", order_id) == "checked"
    assert await pool.fetchval(
        """SELECT count(*) FROM order_events
            WHERE order_id=$1 AND to_state='submitted'""", order_id) == 0


# --- G1: structured logs ------------------------------------------------------


def test_the_json_formatter_keeps_the_message_and_adds_the_context():
    import logging

    from app import logs

    with logs.bind_ctx(run_id="r-1", order_id="o-1", network="paper"):
        record = logging.LogRecord("exec", logging.INFO, __file__, 1,
                                   "order %s acked", ("o-1",), None)
        out = json.loads(logs.JsonFormatter().format(record))
    assert out["message"] == "order o-1 acked" and out["level"] == "INFO"
    assert out["logger"] == "exec" and out["ts"]
    assert (out["run_id"], out["order_id"], out["network"]) == ("r-1", "o-1", "paper")


async def test_a_log_line_from_the_order_path_carries_run_and_order_ids(pool):
    """Context is bound at the executor's entry points, not passed by hand: any
    line logged inside an order path carries its ids."""
    import logging

    from app import logs

    lines: list[dict] = []

    class Cap(logging.Handler):
        def emit(self, record):
            lines.append(json.loads(logs.JsonFormatter().format(record)))

    handler = Cap()
    logger = logging.getLogger("exec")
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    try:
        _run_id, intent = await seed_run(pool)
        res = await execute_approved(pool, intent.intent_id, venue=FakeVenue())
    finally:
        logger.removeHandler(handler)

    acked = [ln for ln in lines if ln["message"].startswith("order ")]
    assert acked, lines
    assert acked[-1]["order_id"] == str(res.order_id)
    assert acked[-1]["run_id"] == str(intent.run_id)
    assert acked[-1]["network"] == NET


# --- G2: the alert channel ----------------------------------------------------


async def test_alerts_post_to_the_webhook_and_never_raise(monkeypatch):
    import httpx

    from app import alerts

    sent: list[dict] = []
    real_client = httpx.AsyncClient

    def ok_handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200)

    monkeypatch.setattr(settings, "alert_webhook_url", "https://hooks.example/x")
    monkeypatch.setattr(alerts.httpx, "AsyncClient",
                        lambda **kw: real_client(transport=httpx.MockTransport(ok_handler)))
    assert await alerts.notify("fill", "BTC buy filled", network="paper") is True
    assert len(sent) == 1
    # one payload both Discord (`content`) and Slack (`text`) accept
    assert "[fill] BTC buy filled" in sent[0]["content"]
    assert sent[0]["text"] == sent[0]["content"] and "network=paper" in sent[0]["text"]

    # a broken endpoint is swallowed: the trade path already moved on
    monkeypatch.setattr(alerts.httpx, "AsyncClient",
                        lambda **kw: real_client(
                            transport=httpx.MockTransport(lambda r: httpx.Response(500))))
    assert await alerts.notify("fill", "BTC buy filled") is False
    monkeypatch.setattr(alerts.httpx, "AsyncClient",
                        lambda **kw: (_ for _ in ()).throw(httpx.ConnectError("down")))
    assert await alerts.notify("fill", "BTC buy filled") is False

    # no URL configured: nothing attempted, nothing raised
    monkeypatch.setattr(settings, "alert_webhook_url", "")
    assert await alerts.notify("fill", "BTC buy filled") is False


async def test_a_fill_a_reject_and_a_kill_each_raise_an_alert(pool, monkeypatch):
    from app import alerts

    seen: list[str] = []

    async def fake_notify(kind, message, **fields):
        seen.append(kind)
        return True

    monkeypatch.setattr(alerts, "notify", fake_notify)

    _run_id, intent = await seed_run(pool)                       # gate pass, no alert
    assert seen == []
    await execute_approved(pool, intent.intent_id, venue=FakeVenue())
    assert "fill" in seen

    await kill.engage(pool, NET, actor="operator", reason="halt trading")
    assert "kill_switch" in seen

    _run2, rejected = await seed_run(pool, with_ticket=False)    # kill blocks the gate
    verdict = await gate(pool, rejected)
    assert verdict.verdict == "reject" and "gate_reject" in seen


# --- audit round: stops on a flat book, IOC pricing, recovery edges, ----------
# --- kill cancel robustness, venue-verified stops, recovery entry point ------


async def test_stop_is_never_placed_on_a_flat_position(pool):
    """The stress-test bug: a deferred fill was ingested after the desk was flat,
    and `_sync_stop` placed a protective stop for a position that no longer
    existed. A flat position must cancel any live stop and say why."""
    _run_id, intent = await seed_run(pool, notional="500")
    # the venue's own fill detail, so a later re-ingest is a no-op for the fills
    fills = [{"tid": "flat-1", "px": "100", "sz": "5", "fee": "0.35"}]
    first = await execute_approved(pool, intent.intent_id,
                                   venue=FakeVenue(venue_fills=fills))
    assert first.state == "filled"
    stop = await pool.fetchrow(
        """SELECT id, cloid FROM orders WHERE parent_order_id=$1 AND order_role='stop'
            AND state <> ALL($2::text[])""", first.order_id, sorted(om.TERMINAL))
    assert stop is not None
    # the position is gone (flattened by another path), the entry row still says 5
    await pool.execute(
        "UPDATE positions SET size=0 WHERE network=$1 AND symbol='BTC'", NET)

    venue = FakeVenue(venue_fills=fills)
    out = await exec_runner.ingest_order(pool, first.order_id, venue=venue)
    assert out.state == "filled"                                   # entry unchanged

    assert venue.submits == []                                     # no new stop sent
    assert venue.cancelled == [stop["cloid"]]                      # the orphan is taken down
    assert await pool.fetchval("SELECT state FROM orders WHERE id=$1",
                               stop["id"]) == "cancelled"
    ev = await pool.fetchrow(
        """SELECT payload FROM order_events
            WHERE order_id=$1 AND reason='position_flat'""", stop["id"])
    assert ev is not None
    audit_row = await pool.fetchrow(
        "SELECT payload FROM audit_log WHERE action='stop_skipped_flat'")
    assert audit_row is not None
    assert json.loads(audit_row["payload"])["live_stop_cancelled"] is True


async def test_market_ioc_is_priced_to_cross_a_book_away_from_the_mark(pool):
    """Two live failures: an IOC priced at the (mainnet) gate mark never crossed the
    testnet book. It is priced at the best ask/bid +- 10 bps now, still capped by
    the gated notional."""
    # buy: best ask 1% above the mark -> the IOC must bid above the ask
    _run_id, intent = await seed_run(pool, notional="500", price="100")
    venue = FakeVenue(book={"buy": Decimal("101"), "sell": Decimal("99")})
    res = await execute_approved(pool, intent.intent_id, venue=venue)
    assert res.state == "filled"
    sent = venue.submits[0]
    assert sent.price > Decimal("101")                       # crosses the ask
    assert sent.size * sent.price <= intent.notional_usd     # ceiling still holds
    assert sent.tif == "Ioc"

    # sell: best bid 1% below the mark -> the IOC must offer below the bid
    _rid, sell = await seed_run(pool, side="sell", notional="500", price="100",
                                stop_loss=Decimal("102"))   # a short's stop is above
    venue2 = FakeVenue(book={"buy": Decimal("101"), "sell": Decimal("99")})
    res2 = await execute_approved(pool, sell.intent_id, venue=venue2)
    assert res2.state == "filled"
    sent2 = venue2.submits[0]
    # at or below the best bid (the coarse sig-fig tick can land ON the bid)
    assert sent2.price <= Decimal("99")
    assert sent2.size * sent2.price <= sell.notional_usd


async def test_hyperliquid_venue_best_price_reads_its_own_book():
    info = FakeInfo(MASTER_AND_AGENT, book={"levels": [[{"px": "99.5", "sz": "1"}],
                                                       [{"px": "100.5", "sz": "1"}]]})
    v = _hl_venue(info)
    assert await v.best_price("BTC", "buy") == Decimal("100.5")   # asks for a buy
    assert await v.best_price("BTC", "sell") == Decimal("99.5")   # bids for a sell
    assert info.calls[-1] == ("/info", {"type": "l2Book", "coin": "BTC"})
    # an empty book is None, never a guess
    assert await _hl_venue(FakeInfo(MASTER_AND_AGENT)).best_price(
        "BTC", "buy") is None


async def test_recovery_never_expires_a_filled_row(pool):
    """`filled -> expired` is operator-only. A lookup that answers "nothing" for a
    filled row defers; expiring it would undo the fill and free a cloid for a
    SECOND entry."""
    _run_id, intent = await seed_run(pool)
    res = await execute_approved(pool, intent.intent_id, venue=FakeVenue())
    assert res.state == "filled"
    row = await pool.fetchrow(
        "SELECT intent_id, run_id, cloid, attempt FROM orders WHERE id=$1", res.order_id)

    out = await exec_runner._recover(pool, FakeVenue(), res.order_id, row["cloid"],
                                     NET, row["run_id"], row["intent_id"],
                                     TimeoutError(), expire_when_absent=True)
    assert out.status == "deferred" and out.state == "filled"
    assert await pool.fetchval("SELECT state FROM orders WHERE id=$1",
                               res.order_id) == "filled"
    assert await pool.fetchval("SELECT count(*) FROM audit_log "
                               "WHERE action='exec_expired'") == 0
    assert await pool.fetchval(
        "SELECT count(*) FROM order_events WHERE reason='recover_deferred'") == 1
    assert await pool.fetchval("SELECT count(*) FROM orders WHERE order_role='entry'") == 1

    # the mirror case still works: a SUBMITTED row with no venue trace expires
    _rid, second = await seed_run(pool, with_ticket=False, notional="200")
    await pool.execute(
        "INSERT INTO approvals (intent_id, run_id, status) VALUES ($1,$2,'approved')",
        second.intent_id, second.run_id)
    expired = await execute_approved(pool, second.intent_id,
                                     venue=FakeVenue(timeout=True))
    assert expired.state == "expired"


async def test_ensure_stop_replaces_a_local_stop_the_venue_does_not_hold(pool):
    """A non-terminal stop row is a claim. `ensure_stop` checks open_orders; absent
    -> cancel the stale row and place a real one (a new attempt/cloid)."""
    _run_id, intent = await seed_run(pool, notional="500", price="100",
                                     stop_loss=Decimal("98"))
    first = await execute_approved(pool, intent.intent_id, venue=FakeVenue())
    assert first.state == "filled"
    stale = await pool.fetchrow(
        """SELECT id, cloid, state FROM orders WHERE parent_order_id=$1
            AND order_role='stop' AND state <> ALL($2::text[])""",
        first.order_id, sorted(om.TERMINAL))
    assert stale["state"] == "acknowledged"

    venue = FakeVenue(verify_ack=True, open_orders=[])   # the venue holds no stop
    out = await exec_runner.ensure_stop(pool, first.order_id, venue=venue)
    assert out["created"] is True and out["state"] == "acknowledged"
    assert out["cloid"] != stale["cloid"]                # a new attempt/cloid
    assert len(venue.submits) == 1 and venue.submits[0].trigger_price == Decimal("98")
    assert await pool.fetchval("SELECT state FROM orders WHERE id=$1",
                               stale["id"]) == "cancelled"
    assert await pool.fetchval("SELECT count(*) FROM audit_log "
                               "WHERE action='stop_missing_on_venue'") == 1

    # the venue now holds it: a second call reports it, sends nothing
    new_row = await pool.fetchrow("SELECT cloid, venue_oid FROM orders WHERE id=$1",
                                  out["stop_order_id"])
    held = FakeVenue(verify_ack=True, open_orders=[{"cloid": new_row["cloid"],
                                                    "oid": new_row["venue_oid"]}])
    again = await exec_runner.ensure_stop(pool, first.order_id, venue=held)
    assert again["created"] is False and held.submits == []


async def test_ensure_stop_refuses_a_flat_position(pool):
    _run_id, intent = await seed_run(pool, notional="500", price="100",
                                     stop_loss=Decimal("98"))
    first = await execute_approved(pool, intent.intent_id, venue=FakeVenue())
    await pool.execute(
        "UPDATE positions SET size=0 WHERE network=$1 AND symbol='BTC'", NET)
    with pytest.raises(exec_runner.ExecRefused, match="flat"):
        await exec_runner.ensure_stop(pool, first.order_id, venue=FakeVenue())


async def test_reconcile_reports_a_filled_entry_whose_stop_is_not_on_the_venue(
        pool, monkeypatch):
    """A filled entry whose protective stop is absent from the venue's open orders
    is `unprotected` in the report — report only, nothing is written."""
    monkeypatch.setattr(settings, "network", "testnet")

    class TestnetVenue(FakeVenue):
        network = "testnet"

    _run_id, intent = await seed_run(pool, notional="500", price="100",
                                     stop_loss=Decimal("98"), network="testnet")
    first = await execute_approved(pool, intent.intent_id,
                                   venue=TestnetVenue(venue_fills=[
                                       {"tid": "u1", "px": "100", "sz": "5", "fee": "0.3"}]))
    assert first.state == "filled"
    stop = await pool.fetchrow(
        """SELECT cloid, venue_oid FROM orders WHERE parent_order_id=$1
            AND order_role='stop' AND state <> ALL($2::text[])""",
        first.order_id, sorted(om.TERMINAL))

    empty = TestnetVenue(verify_ack=True, open_orders=[])
    diffs = (await rec.reconcile(pool, "testnet", venue=empty))["diffs"]
    assert [u["order_id"] for u in diffs["unprotected"]] == [str(first.order_id)]
    # report only: the local stop row is untouched
    assert await pool.fetchval("SELECT state FROM orders WHERE parent_order_id=$1 "
                               "AND order_role='stop'", first.order_id) == "acknowledged"

    held = TestnetVenue(verify_ack=True,
                        open_orders=[{"cloid": stop["cloid"], "oid": stop["venue_oid"]}])
    diffs = (await rec.reconcile(pool, "testnet", venue=held))["diffs"]
    assert diffs["unprotected"] == []


async def test_kill_cancel_pass_survives_a_duplicate_stop_insert(pool, monkeypatch):
    """A uniqueness race on the replacement stop used to abort the whole kill pass,
    leaving the rest of the book live."""
    _run_id, intent = await seed_run(pool, with_ticket=False, notional="500")
    await pool.execute(
        "INSERT INTO approvals (intent_id, run_id, status) VALUES ($1,$2,'approved')",
        intent.intent_id, intent.run_id)
    first = await execute_approved(pool, intent.intent_id,
                                  venue=FakeVenue(fill_size=Decimal("2")))
    assert first.state == "partially_filled"

    real_insert = om.insert_order

    async def duplicate_stop(conn, **kw):
        if kw.get("order_role") == "stop" and kw.get("attempt", 0) >= 1:
            raise om.DuplicateOrder("simulated stop uniqueness race")
        return await real_insert(conn, **kw)

    monkeypatch.setattr(om, "insert_order", duplicate_stop)
    venue = FakeVenue(venue_status="open",
                      venue_fills=[{"tid": "k1", "px": "100", "sz": "2", "fee": "0.1"},
                                   {"tid": "k2", "px": "100", "sz": "1", "fee": "0.1"}])
    monkeypatch.setattr(rec, "build_venue", lambda *a, **k: venue)
    report = await kill.engage(pool, NET, actor="operator", reason="halt",
                               cancel_apply=True)

    entry = await pool.fetchrow("SELECT state, filled_size FROM orders WHERE id=$1",
                                first.order_id)
    assert entry["state"] == "cancelled"                    # the pass completed
    assert Decimal(entry["filled_size"]) == 3
    assert report["failed"] == []                           # nothing aborted the pass
    # the duplicate is recorded rather than raised out of the pass
    assert await pool.fetchval(
        "SELECT count(*) FROM audit_log WHERE action='stop_place_failed' AND "
        "payload->>'reason' LIKE 'duplicate%'") >= 1


async def test_recover_covers_every_non_terminal_order(pool):
    from app.exec.recover import recover_orders

    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO orders (intent_id, network, venue, symbol, side, order_type,
                                   tif, size, cloid, state, order_role)
               VALUES
                 (gen_random_uuid(),'testnet','hyperliquid','BTC','buy','limit','Gtc',
                  1,'0xrec1','submitted','entry'),
                 (gen_random_uuid(),'testnet','hyperliquid','ETH','buy','limit','Gtc',
                  2,'0xrec2','acknowledged','entry'),
                 (gen_random_uuid(),'testnet','hyperliquid','SOL','buy','limit','Gtc',
                  3,'0xrec3','filled','entry')""")

    out = await recover_orders(pool, "testnet", venue=FakeVenue(venue_has_order=True))
    assert {r["cloid"] for r in out} == {"0xrec1", "0xrec2"}   # the filled row skipped
    assert all(r["state_after"] == "acknowledged" for r in out)
    assert await pool.fetchval("SELECT count(*) FROM orders WHERE state='acknowledged'"
                               ) == 2
    assert await pool.fetchval(
        "SELECT count(*) FROM audit_log WHERE action='fills_ingested'") >= 2


# --- target-network stop safety: a stop must be safe for the ACTUAL fill ---------


async def test_stop_wrong_side_after_fill_is_reanchored_not_naked(pool):
    """The live bug: gate mark 100 with a 1% stop 98, the target book fills at 90.
    The intent's stop would sit ABOVE the fill and fire on placement. It is
    re-anchored to the fill-side boundary using the intent's own 2-point distance
    (-> 88), audited, and placed — never left naked and never silently dropped."""
    _run_id, intent = await seed_run(pool, notional="500", price="100",
                                     stop_loss=Decimal("98"))
    fake = FakeVenue(fill_px=Decimal("90"))
    res = await execute_approved(pool, intent.intent_id, venue=fake)
    assert res.state == "filled" and res.stop_order_id

    assert await pool.fetchval("SELECT avg_fill_price FROM orders WHERE id=$1",
                               res.order_id) == Decimal("90")
    stops = [o for o in fake.submits if o.trigger_price is not None]
    assert len(stops) == 1
    assert stops[0].side == "sell" and stops[0].reduce_only
    assert stops[0].trigger_price == Decimal("88")           # 2 points below the FILL
    assert stops[0].trigger_price < Decimal("90")
    assert await pool.fetchval(
        "SELECT count(*) FROM audit_log WHERE action='stop_reanchored'") == 1
    assert await pool.fetchval(
        "SELECT count(*) FROM order_events WHERE reason='stop_reanchored'") == 1
    # the placement is live, so the position is protected
    assert await pool.fetchval(
        "SELECT count(*) FROM orders WHERE parent_order_id=$1 AND order_role='stop' "
        "AND state <> ALL($2::text[])", res.order_id, sorted(om.TERMINAL)) == 1


async def test_resting_entry_rechecks_stop_each_ingest(pool):
    """The side check runs on EVERY sync, not only at entry: a resting entry fills in
    two ingests, and each ingest places/resizes a stop that is safe for the fill."""
    _run_id, intent = await seed_run(pool, notional="500", price="100",
                                     order_type="limit", limit_price=Decimal("100"),
                                     stop_loss=Decimal("98"))
    rest = FakeVenue(ack="rest")
    res = await execute_approved(pool, intent.intent_id, venue=rest)
    assert res.state == "acknowledged" and res.stop_order_id is None

    ing1 = FakeVenue(venue_fills=[{"tid": "t1", "px": "90", "sz": "2", "fee": "0"}],
                     venue_status="open")
    r1 = await exec_runner.ingest_order(pool, res.order_id, venue=ing1)
    assert r1.state == "partially_filled"
    first = [o for o in ing1.submits if o.trigger_price is not None]
    assert len(first) == 1 and first[0].trigger_price == Decimal("88")
    assert first[0].size == Decimal("2")

    ing2 = FakeVenue(venue_fills=[{"tid": "t1", "px": "90", "sz": "2", "fee": "0"},
                                  {"tid": "t2", "px": "90", "sz": "3", "fee": "0"}],
                     venue_status="open")
    r2 = await exec_runner.ingest_order(pool, res.order_id, venue=ing2)
    assert r2.state == "filled"
    second = [o for o in ing2.submits if o.trigger_price is not None]
    assert len(second) == 1 and second[0].trigger_price == Decimal("88")
    assert second[0].size == Decimal("5")                    # resized to the fill
    live = await pool.fetch(
        "SELECT size, price FROM orders WHERE parent_order_id=$1 AND order_role='stop' "
        "AND state <> ALL($2::text[])", res.order_id, sorted(om.TERMINAL))
    assert len(live) == 1 and live[0]["price"] == Decimal("88")


# --- C5: approval decision auto-executes (AUTO_EXECUTE_ON_APPROVE toggle) ------


async def _api_client(pool):
    from app import api as api_mod

    api_mod.app.state.pool = pool
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=api_mod.app),
                             base_url="http://test")


async def test_approve_decision_auto_executes_when_toggle_is_on(pool, monkeypatch):
    monkeypatch.setattr(settings, "operator_password", "secret")
    monkeypatch.setattr(settings, "network", "paper")
    monkeypatch.setattr(settings, "auto_execute_on_approve", True)
    _run_id, intent = await seed_run(pool, notional="500", approved=False)

    async with await _api_client(pool) as c:
        r = await c.post(f"/api/approvals/{intent.intent_id}/decide",
                         json={"action": "approve"},
                         headers={"x-operator-password": "secret"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["approval"]["status"] == "approved"
    ex = body["execution"]
    assert ex["status"] == "executed" and ex["state"] == "filled"
    assert ex["stop_order_id"]
    assert Decimal(ex["filled_size"]) == Decimal("4.99500")
    order = await pool.fetchrow(
        "SELECT state, filled_size, gate_verdict_id FROM orders "
        "WHERE intent_id=$1 AND order_role='entry'", intent.intent_id)
    assert order["state"] == "filled"
    assert Decimal(order["filled_size"]) == Decimal("4.99500")
    assert await pool.fetchval(
        "SELECT state FROM orders WHERE id=$1", UUID(ex["stop_order_id"])) == "acknowledged"


async def test_approve_decision_does_not_execute_when_toggle_is_off(pool, monkeypatch):
    monkeypatch.setattr(settings, "operator_password", "secret")
    monkeypatch.setattr(settings, "network", "paper")
    monkeypatch.setattr(settings, "auto_execute_on_approve", False)
    _run_id, intent = await seed_run(pool, notional="500", approved=False)

    async with await _api_client(pool) as c:
        r = await c.post(f"/api/approvals/{intent.intent_id}/decide",
                         json={"action": "approve"},
                         headers={"x-operator-password": "secret"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["approval"]["status"] == "approved"
    assert "execution" not in body
    assert await pool.fetchval("SELECT count(*) FROM orders") == 0
    ticket = await pool.fetchrow(
        "SELECT status, claimed_at FROM approvals WHERE intent_id=$1", intent.intent_id)
    assert ticket["status"] == "approved" and ticket["claimed_at"] is None


async def test_approve_auto_execute_is_refused_by_kill_switch_and_releases_claim(
        pool, monkeypatch):
    monkeypatch.setattr(settings, "operator_password", "secret")
    monkeypatch.setattr(settings, "network", "paper")
    monkeypatch.setattr(settings, "auto_execute_on_approve", True)
    _run_id, intent = await seed_run(pool, notional="500", approved=False)
    await kill.engage(pool, "paper", actor="operator", reason="halt")

    async with await _api_client(pool) as c:
        r = await c.post(f"/api/approvals/{intent.intent_id}/decide",
                         json={"action": "approve"},
                         headers={"x-operator-password": "secret"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["approval"]["status"] == "approved"
    assert body["execution"]["status"] == "refused"
    assert "kill_switch" in body["execution"]["reason"]
    assert await pool.fetchval("SELECT count(*) FROM orders") == 0
    ticket = await pool.fetchrow(
        "SELECT status, claimed_at FROM approvals WHERE intent_id=$1", intent.intent_id)
    assert ticket["status"] == "approved" and ticket["claimed_at"] is None
    assert await pool.fetchval(
        "SELECT count(*) FROM audit_log WHERE action='approval_claim_released'") == 1


async def test_approve_auto_execute_refuses_network_mismatch(pool, monkeypatch):
    monkeypatch.setattr(settings, "operator_password", "secret")
    monkeypatch.setattr(settings, "auto_execute_on_approve", True)
    _run_id, intent = await seed_run(pool, notional="500", approved=False, network="paper")
    monkeypatch.setattr(settings, "network", "testnet")

    async with await _api_client(pool) as c:
        r = await c.post(f"/api/approvals/{intent.intent_id}/decide",
                         json={"action": "approve"},
                         headers={"x-operator-password": "secret"})
    assert r.status_code == 200, r.text
    ex = r.json()["execution"]
    assert ex["status"] == "refused" and "network mismatch" in ex["reason"]
    assert await pool.fetchval("SELECT count(*) FROM orders") == 0
    assert await pool.fetchval(
        "SELECT claimed_at FROM approvals WHERE intent_id=$1", intent.intent_id) is None


async def test_approve_auto_execute_refused_while_mainnet_is_locked(pool, monkeypatch):
    monkeypatch.setattr(settings, "operator_password", "secret")
    monkeypatch.setattr(settings, "network", "mainnet")
    monkeypatch.setattr(settings, "auto_execute_on_approve", True)
    at = await seed_market(pool)
    run_id = await insert_run(pool, as_of=at, symbol="BTC", network="mainnet",
                              model_profile="test")
    intent = mk_intent(run_id=run_id, as_of=at, notional_usd=Decimal("100"))
    await insert_agent_output(pool, run_id, role="trader", stage="intent", model="test",
                              content=intent.model_dump(), usage=Usage())
    await insert_decision(pool, run_id, intent_id=intent.intent_id, approved=True,
                          action="approve", final_notional=Decimal("100"), reasons=["x"])
    await pool.execute("INSERT INTO approvals (intent_id, run_id, status) "
                       "VALUES ($1,$2,'pending')", intent.intent_id, run_id)

    async with await _api_client(pool) as c:
        r = await c.post(f"/api/approvals/{intent.intent_id}/decide",
                         json={"action": "approve"},
                         headers={"x-operator-password": "secret"})
    assert r.status_code == 200, r.text
    ex = r.json()["execution"]
    assert ex["status"] == "refused" and "network_locked" in ex["reason"]
    assert await pool.fetchval("SELECT count(*) FROM orders") == 0
    assert await pool.fetchval(
        "SELECT claimed_at FROM approvals WHERE intent_id=$1", intent.intent_id) is None


async def test_approve_auto_execute_venue_setup_error_releases_claim(pool, monkeypatch):
    """A DNS/transport failure building the venue client is a pre-submit refusal:
    the claim is released (audited), the approval stays recorded, no order exists."""
    monkeypatch.setattr(settings, "operator_password", "secret")
    monkeypatch.setattr(settings, "network", "paper")
    monkeypatch.setattr(settings, "auto_execute_on_approve", True)
    _run_id, intent = await seed_run(pool, notional="500", approved=False)

    def boom(*_a, **_k):
        raise ConnectionError("no dns for venue")

    monkeypatch.setattr(exec_runner, "build_venue", boom)
    async with await _api_client(pool) as c:
        r = await c.post(f"/api/approvals/{intent.intent_id}/decide",
                         json={"action": "approve"},
                         headers={"x-operator-password": "secret"})
    assert r.status_code == 200, r.text
    ex = r.json()["execution"]
    assert ex["status"] == "refused"
    assert "venue_unavailable" in ex["reason"] and "no dns for venue" in ex["reason"]
    assert await pool.fetchval("SELECT count(*) FROM orders") == 0
    ticket = await pool.fetchrow(
        "SELECT status, claimed_at FROM approvals WHERE intent_id=$1", intent.intent_id)
    assert ticket["status"] == "approved" and ticket["claimed_at"] is None
    assert await pool.fetchval(
        "SELECT count(*) FROM audit_log WHERE action='approval_claim_released'") == 1
    assert await pool.fetchval(
        "SELECT count(*) FROM audit_log WHERE action='exec_refused'") == 1


async def test_approve_auto_execute_sz_decimals_error_releases_claim(pool, monkeypatch):
    """A venue read failure after the claim is also a clean pre-submit refusal."""
    class BrokenMeta:
        async def sz_decimals(self, symbol):
            raise ConnectionError("meta unreachable")

        async def aclose(self):
            return None

    _run_id, intent = await seed_run(pool, notional="500", approved=True)
    res = await execute_approved(pool, intent.intent_id, venue=BrokenMeta())
    assert res.status == "refused"
    assert "venue_unavailable" in res.reason and "meta unreachable" in res.reason
    assert await pool.fetchval("SELECT count(*) FROM orders") == 0
    ticket = await pool.fetchrow(
        "SELECT status, claimed_at FROM approvals WHERE intent_id=$1", intent.intent_id)
    assert ticket["status"] == "approved" and ticket["claimed_at"] is None
    assert await pool.fetchval(
        "SELECT count(*) FROM audit_log WHERE action='approval_claim_released'") == 1


async def test_approve_auto_execute_unexpected_error_releases_claim(pool, monkeypatch):
    """The API safety net: an unexpected post-claim exception with no order row
    must not strand the ticket's claim."""
    monkeypatch.setattr(settings, "operator_password", "secret")
    monkeypatch.setattr(settings, "network", "paper")
    monkeypatch.setattr(settings, "auto_execute_on_approve", True)
    _run_id, intent = await seed_run(pool, notional="500", approved=False)

    async def crash(pool_, intent_id):
        row = await pool_.fetchrow("SELECT run_id FROM approvals WHERE intent_id=$1", intent_id)
        await approvals.claim(pool_, intent_id, row["run_id"], mode=GateMode.APPROVAL)
        raise RuntimeError("boom after claim")

    monkeypatch.setattr(exec_runner, "execute_approved", crash)
    async with await _api_client(pool) as c:
        r = await c.post(f"/api/approvals/{intent.intent_id}/decide",
                         json={"action": "approve"},
                         headers={"x-operator-password": "secret"})
    assert r.status_code == 200, r.text
    ex = r.json()["execution"]
    assert ex["status"] == "error" and "boom after claim" in ex["reason"]
    assert await pool.fetchval("SELECT count(*) FROM orders") == 0
    ticket = await pool.fetchrow(
        "SELECT status, claimed_at FROM approvals WHERE intent_id=$1", intent.intent_id)
    assert ticket["status"] == "approved" and ticket["claimed_at"] is None
    assert await pool.fetchval(
        "SELECT count(*) FROM audit_log WHERE action='approval_claim_released'") == 1


async def test_reject_and_edit_never_auto_execute(pool, monkeypatch):
    monkeypatch.setattr(settings, "operator_password", "secret")
    monkeypatch.setattr(settings, "network", "paper")
    monkeypatch.setattr(settings, "auto_execute_on_approve", True)
    _run1, rejected = await seed_run(pool, notional="500", approved=False)
    _run2, edited = await seed_run(pool, notional="500", approved=False)

    async with await _api_client(pool) as c:
        r1 = await c.post(f"/api/approvals/{rejected.intent_id}/decide",
                          json={"action": "reject"},
                          headers={"x-operator-password": "secret"})
        r2 = await c.post(f"/api/approvals/{edited.intent_id}/decide",
                          json={"action": "edit", "notional": "300"},
                          headers={"x-operator-password": "secret"})
    assert r1.status_code == 200 and r2.status_code == 200
    assert "execution" not in r1.json() and "execution" not in r2.json()
    assert r2.json()["new_ticket"] is True
    assert await pool.fetchval("SELECT count(*) FROM orders") == 0


async def test_ack_verification_retries_briefly_on_indexing_lag(pool, monkeypatch):
    """Live: an IOC ack was filled, but `/info orderStatus` returned unknown on the
    first read and known `filled` a moment later. A bounded retry records the fill
    instead of deferring — and never resubmits."""
    monkeypatch.setattr(exec_runner, "ACK_VERIFY_DELAY_S", 0.01)

    class LaggingVenue(FakeVenue):
        def __init__(self, **kw):
            super().__init__(verify_ack=True, **kw)
            self.status_calls = 0

        async def order_status_by_cloid(self, cloid):
            self.status_calls += 1
            if self.status_calls == 1:
                return None
            return {"status": "order", "order": {
                "order": {"coin": "BTC", "oid": 9001, "cloid": cloid},
                "status": "filled", "statusTimestamp": 1}}

    venue = LaggingVenue()
    _run_id, intent = await seed_run(pool, notional="500")
    res = await execute_approved(pool, intent.intent_id, venue=venue)
    assert res.status == "executed" and res.state == "filled"
    assert venue.status_calls == 2
    assert len([o for o in venue.submits if o.trigger_price is None]) == 1
    pos = await pool.fetchrow(
        "SELECT size FROM positions WHERE network=$1 AND symbol='BTC'", NET)
    assert Decimal(pos["size"]) == Decimal("5")
    assert await pool.fetchval(
        "SELECT count(*) FROM audit_log WHERE action='exec_unverified'") == 0


async def test_ack_verification_uses_late_venue_fill_detail(pool, monkeypatch):
    """When the venue confirms the order on retry and exposes its real fill detail,
    record that fill id/price/fee instead of the ack aggregate fallback."""
    monkeypatch.setattr(exec_runner, "ACK_VERIFY_DELAY_S", 0.01)

    class LateFillVenue(FakeVenue):
        def __init__(self, **kw):
            super().__init__(verify_ack=True, **kw)
            self.status_calls = 0
            self.fill_calls = 0

        async def order_status_by_cloid(self, cloid):
            self.status_calls += 1
            if self.status_calls == 1:
                return None
            return {"status": "order", "order": {
                "order": {"coin": "BTC", "oid": 9001, "cloid": cloid},
                "status": "filled", "statusTimestamp": 1}}

        async def fills_by_cloid(self, cloid):
            self.fill_calls += 1
            if self.fill_calls == 1:
                return []
            return [{"tid": "late-1", "px": "101", "sz": "5", "fee": "0.42"}]

    _run_id, intent = await seed_run(pool, notional="500")
    res = await execute_approved(pool, intent.intent_id, venue=LateFillVenue())
    assert res.status == "executed" and res.state == "filled"
    fill = await pool.fetchrow(
        "SELECT venue_fill_id, price, size, fee_usd FROM fills WHERE order_id=$1",
        res.order_id)
    assert fill["venue_fill_id"] == "late-1"
    assert Decimal(fill["price"]) == Decimal("101")
    assert Decimal(fill["size"]) == Decimal("5")
    assert Decimal(fill["fee_usd"]) == Decimal("0.42")
