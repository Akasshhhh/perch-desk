"""C5 integration endpoints: state, runs, stream replay, desk, history.

The routes read rows C2/C3/C4 wrote; TestClient gets the fixture pool on
`app.state` so no lifespan runs and no LLM/venue is involved.
"""
import json
from datetime import UTC, datetime
from uuid import uuid4

import httpx

from app import api as api_mod
from app.config import settings
from app.risk import kill


def _intent(run_id, intent_id):
    return {
        "intent_id": str(intent_id), "run_id": str(run_id),
        "as_of": datetime.now(tz=UTC).isoformat(), "symbol": "BTC", "side": "buy",
        "notional_usd": "500", "order_type": "market", "limit_price": None,
        "leverage": "2", "stop_loss": "95000", "take_profit": None,
        "reduce_only": False, "time_in_force": "Ioc",
        "thesis": "trend continuation above the range high",
        "invalidation": "lose the range low on a close",
    }


async def _client(pool):
    api_mod.app.state.pool = pool
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=api_mod.app),
                             base_url="http://test")


async def test_state_reports_network_kill_switch_and_mainnet_lock(pool):
    await kill.engage(pool, "paper", actor="operator", reason="test halt")
    async with await _client(pool) as c:
        r = await c.get("/api/state")
    assert r.status_code == 200
    body = r.json()
    assert body["network"] == settings.network
    assert body["kill_switch"]["engaged"] is True
    assert body["kill_switch"]["reason"] == "test halt"
    assert body["model_profile"] in ("free", "paid")
    assert body["mainnet"]["locked"] is True
    assert isinstance(body["operator_surface"], bool)


async def test_runs_list_detail_and_404(pool):
    run_id = uuid4()
    intent_id = uuid4()
    await pool.execute(
        "INSERT INTO runs (id, as_of, symbol, network, model_profile, status) "
        "VALUES ($1, now(), 'BTC', 'paper', 'free', 'completed')", run_id)
    await pool.execute(
        "INSERT INTO agent_outputs (run_id, role, stage, model, content) "
        "VALUES ($1, 'trader', 'intent', 'fake', $2)",
        run_id, json.dumps(_intent(run_id, intent_id)))
    checks = [{"name": "kill_switch", "ok": True, "observed": "disengaged",
               "limit": "must be disengaged", "reason": None}]
    await pool.execute(
        """INSERT INTO gate_verdicts (intent_id, run_id, network, mode, verdict,
                                      checks, reasons) VALUES ($1,$2,'paper',
                                      'approval','pass',$3,'{}')""",
        intent_id, run_id, json.dumps(checks))
    await pool.execute("INSERT INTO approvals (intent_id, run_id) VALUES ($1,$2)",
                       intent_id, run_id)

    async with await _client(pool) as c:
        listed = (await c.get("/api/runs")).json()
        detail = (await c.get(f"/api/runs/{run_id}")).json()
        missing = await c.get(f"/api/runs/{uuid4()}")

    assert [r["id"] for r in listed["runs"]] == [str(run_id)]
    assert listed["runs"][0]["status"] == "completed"
    assert detail["intent"]["symbol"] == "BTC"
    assert detail["verdict"]["verdict"] == "pass"
    assert detail["verdict"]["checks"][0]["name"] == "kill_switch"
    assert detail["approval"]["status"] == "pending"
    assert missing.status_code == 404


async def test_stream_replays_a_finished_run_then_closes(pool):
    run_id = uuid4()
    intent_id = uuid4()
    await pool.execute(
        "INSERT INTO runs (id, as_of, symbol, network, model_profile, status, "
        "finished_at) VALUES ($1, now(), 'BTC', 'paper', 'free', 'completed', now())",
        run_id)
    await pool.execute(
        "INSERT INTO agent_outputs (run_id, role, stage, model, content) "
        "VALUES ($1, 'analyst', 'market', 'fake', '{\"summary\": \"ok\"}')", run_id)
    await pool.execute(
        "INSERT INTO agent_outputs (run_id, role, stage, model, content) "
        "VALUES ($1, 'trader', 'intent', 'fake', $2)", run_id,
        json.dumps(_intent(run_id, intent_id)))
    await pool.execute(
        """INSERT INTO gate_verdicts (intent_id, run_id, network, mode, verdict,
                                      checks) VALUES ($1,$2,'paper','approval',
                                      'reject',$3)""",
        intent_id, run_id, json.dumps([]))

    async with await _client(pool) as c:
        async with c.stream("GET", f"/api/runs/{run_id}/stream") as r:
            assert r.headers["content-type"].startswith("text/event-stream")
            text = "".join([chunk async for chunk in r.aiter_text()])

    events = [ln[len("event: "):] for ln in text.splitlines()
              if ln.startswith("event: ")]
    assert events == ["stage", "agent_delta", "agent_done", "stage", "agent_delta",
                      "agent_done", "intent", "verdict", "done"]
    assert '"status": "completed"' in text


async def test_desk_shape_on_paper(pool):
    async with await _client(pool) as c:
        body = (await c.get("/api/desk")).json()
    assert body["network"] == settings.network
    assert body["equity"]["source"] == "paper"
    assert body["positions"] == [] and body["orders"] == [] and body["fills"] == []
    assert body["updated_at"]


async def test_history_shape(pool):
    async with await _client(pool) as c:
        body = (await c.get("/api/history")).json()
    assert body["cost"]["runs"] == 0
    assert body["latency"]["samples"] == 0
    assert [b["label"] for b in body["latency"]["buckets"]][-1].endswith("ms+")
    for key in ("runs", "decisions", "orders", "audit"):
        assert isinstance(body[key], list)


def test_run_start_and_operator_probe_require_the_password(monkeypatch):
    from fastapi.routing import APIRoute
    from fastapi.testclient import TestClient

    from app.exec.api import require_operator

    writes = [r for r in api_mod.app.routes if isinstance(r, APIRoute)
              and r.methods & {"POST", "PUT", "PATCH", "DELETE"}]
    for r in writes:
        assert require_operator in [d.call for d in r.dependant.dependencies], r.path

    monkeypatch.setattr(settings, "operator_password", "")
    client = TestClient(api_mod.app)   # no lifespan: auth is checked before the pool
    assert client.post("/api/runs", json={"symbol": "BTC"}).status_code == 503
    assert client.get("/api/operator/verify").status_code == 503
    monkeypatch.setattr(settings, "operator_password", "secret")
    assert client.post("/api/runs", json={"symbol": "BTC"}).status_code == 401
    assert client.get("/api/operator/verify",
                      headers={"x-operator-password": "wrong"}).status_code == 401


async def test_stream_unknown_run_emits_error(pool):
    """The generator reports an unknown id instead of hanging the connection."""
    async with await _client(pool) as c:
        async with c.stream("GET", f"/api/runs/{uuid4()}/stream") as r:
            text = "".join([chunk async for chunk in r.aiter_text()])
    assert "event: error" in text


# --- POST /api/runs: exactly one row, terminal status, stream terminates ------

from datetime import timedelta  # noqa: E402

from app.agents.persist import insert_run  # noqa: E402
from app.agents.providers import Budget, FakeProvider, ProviderSet  # noqa: E402


async def _wait_terminal(pool, run_id, timeout=30.0):
    deadline = datetime.now(tz=UTC) + timedelta(seconds=timeout)
    while datetime.now(tz=UTC) < deadline:
        row = await pool.fetchrow("SELECT status, error FROM runs WHERE id=$1", run_id)
        if row and row["status"] in ("completed", "no_trade", "failed", "budget_exceeded"):
            return row
        await __import__("asyncio").sleep(0.05)
    raise AssertionError(f"run {run_id} never reached a terminal status")


async def test_run_one_reuses_a_pre_created_row(pool):
    """The API pre-creates the run; run_one must not insert a second one."""
    from app.agents.runner import run_one
    from tests.test_pipeline import seed_market

    await seed_market(pool)
    run_id = await insert_run(pool, as_of=datetime(2026, 11, 1, 12, 0, tzinfo=UTC),
                              symbol="BTC", network="paper", model_profile="free",
                              status="queued")
    providers = ProviderSet({"free": FakeProvider(), "paid": FakeProvider("fake-paid")})
    outcome = await run_one(pool, "BTC", datetime(2026, 11, 1, 12, 0, tzinfo=UTC),
                            "free", providers, Budget(), {"profiles": {}}, run_id=run_id)

    assert outcome.run_id == run_id
    assert await pool.fetchval("SELECT count(*) FROM runs") == 1
    row = await pool.fetchrow("SELECT status FROM runs WHERE id=$1", run_id)
    assert row["status"] in ("completed", "no_trade")
    assert await pool.fetchval("SELECT count(*) FROM agent_outputs WHERE run_id=$1",
                               run_id) > 0


async def test_post_runs_creates_one_row_and_its_stream_terminates(pool, monkeypatch):
    """The route's background task ends the run; the stream then emits done."""
    from app.agents import runner

    async def fake_run_one(pool_, symbol, as_of, profile="free", **kwargs):
        run_id = kwargs["run_id"]
        await pool_.execute(
            "UPDATE runs SET status='failed', error='stub', finished_at=now() WHERE id=$1",
            run_id)
        return runner.RunOutcome(run_id, "failed", None, None, "stub")

    monkeypatch.setattr(runner, "run_one", fake_run_one)
    monkeypatch.setattr(settings, "operator_password", "secret")
    monkeypatch.setattr(settings, "network", "paper")

    async with await _client(pool) as c:
        res = await c.post("/api/runs", json={"symbol": "BTC", "model_profile": "free"},
                           headers={"x-operator-password": "secret"})
        assert res.status_code == 202, res.text
        run_id = res.json()["run_id"]
        row = await _wait_terminal(pool, run_id)
        assert row["status"] == "failed"
        assert await pool.fetchval("SELECT count(*) FROM runs") == 1
        async with c.stream("GET", f"/api/runs/{run_id}/stream") as stream:
            text = "".join([chunk async for chunk in stream.aiter_text()])
    assert "event: done" in text
    assert '"status": "failed"' in text


async def test_post_runs_rejects_a_future_as_of(pool, monkeypatch):
    monkeypatch.setattr(settings, "operator_password", "secret")
    future = (datetime.now(tz=UTC) + timedelta(hours=1)).isoformat()
    async with await _client(pool) as c:
        res = await c.post("/api/runs", json={"symbol": "BTC", "as_of": future},
                           headers={"x-operator-password": "secret"})
    assert res.status_code == 422
    assert "future" in res.json()["detail"]


async def test_api_kill_engage_cancels_a_paper_order(pool, monkeypatch):
    """The operator kill button must take the orders off the book, not just block."""
    monkeypatch.setattr(settings, "operator_password", "secret")
    monkeypatch.setattr(settings, "network", "paper")
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO orders (intent_id, network, venue, symbol, side, order_type,
                                   tif, size, cloid, state, order_role)
               VALUES (gen_random_uuid(),'paper','hyperliquid','BTC','buy','limit','Gtc',
                       1,'0xkillme','acknowledged','entry')""")

    import httpx

    from app import api as api_mod

    api_mod.app.state.pool = pool
    transport = httpx.ASGITransport(app=api_mod.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        r = await c.post("/api/kill-switch",
                         json={"engage": True, "reason": "operator halt"},
                         headers={"x-operator-password": "secret"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["engaged"] is True and "0xkillme" in body["cancel_pass"]["cancelled"]
    assert await pool.fetchval("SELECT state FROM orders WHERE cloid='0xkillme'") == \
        "cancelled"


async def test_desk_and_positions_omit_flat_zero_size_rows(pool, monkeypatch):
    """A closed/flat row (size 0) is not an open position; the desk shows flat."""
    monkeypatch.setattr(settings, "operator_password", "secret")
    monkeypatch.setattr(settings, "network", "paper")
    await pool.execute(
        """INSERT INTO positions (network, symbol, size, entry_price, mark_price)
           VALUES ('paper','BTC',0,NULL,NULL), ('paper','ETH',2,100,110)""")
    async with await _client(pool) as c:
        desk = (await c.get("/api/desk")).json()
        pos = (await c.get("/api/positions")).json()
    assert [p["symbol"] for p in desk["positions"]] == ["ETH"]
    rows = pos["positions"] if isinstance(pos, dict) else pos
    assert [p["symbol"] for p in rows] == ["ETH"]


async def test_desk_equity_prefers_account_value_over_withdrawable(monkeypatch):
    """With a position open the venue's withdrawable drops by margin used; desk
    equity must show accountValue from margin_summary, not withdrawable."""
    from app.exec import venue as venue_mod

    class FakeVenue:
        async def account(self):
            return {"network": "testnet", "address": "0xabc",
                    "margin_summary": {"accountValue": "398.05",
                                       "totalMarginUsed": "116.0"},
                    "withdrawable": "282.05"}

        async def aclose(self):
            return None

    from app import api_c5

    monkeypatch.setattr(venue_mod, "build_venue", lambda *a, **k: FakeVenue())
    out = await api_c5._equity("testnet")
    assert out["value"] == "398.05" and out["source"] == "venue"
