"""DB-backed tests. All venue responses come from recorded fixtures (no live network);
the whole suite skips cleanly when postgres is not reachable.

Tests run against a dedicated `desk_test` database (auto-created) so they never
touch real backfilled data.
"""
import json
import os
from pathlib import Path

import asyncpg
import httpx
import pytest

from app.market.rest import HyperliquidRest

FIXTURES = Path(__file__).parent / "fixtures"


def fixture_client() -> HyperliquidRest:
    """Venue client replaying recorded responses; every symbol serves the same fixtures."""
    table = {
        "candleSnapshot": "candles_btc.json",
        "fundingHistory": "funding_btc.json",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        name = table[payload["type"]]
        return httpx.Response(200, content=(FIXTURES / name).read_bytes())

    return HyperliquidRest("https://fixture.local", transport=httpx.MockTransport(handler))


def _test_dsn() -> str:
    """DATABASE_URL with the db name swapped to `desk_test` (created below)."""
    url = os.environ.get("DATABASE_URL", "postgresql+asyncpg://desk:desk@localhost:5432/desk")
    base = url.replace("+asyncpg", "", 1)
    return base.rsplit("/", 1)[0] + "/desk_test"


async def _ensure_test_db() -> None:
    base = os.environ.get("DATABASE_URL", "postgresql+asyncpg://desk:desk@localhost:5432/desk")
    base = base.replace("+asyncpg", "", 1)
    admin = base.rsplit("/", 1)[0] + "/postgres"
    conn = await asyncpg.connect(admin)
    try:
        await conn.execute('CREATE DATABASE "desk_test"')
    except asyncpg.DuplicateDatabaseError:
        pass
    finally:
        await conn.close()


TRUNCATE = """TRUNCATE candles, funding_rates, open_interest, mark_prices,
       network_marks, orderbook_snapshots, news_items, data_health, backfill_state,
       runs, agent_outputs, chop_scores, decisions,
       gate_verdicts, audit_log, kill_switch, approvals, positions,
       orders, order_events, fills, latency_samples, reconciliations,
       network_unlocks, chat_turns, chat_confirms CASCADE"""


@pytest.fixture
async def pool():
    try:
        await _ensure_test_db()
        p = await asyncpg.create_pool(_test_dsn(), min_size=1, max_size=2)
    except (OSError, asyncpg.PostgresError) as e:
        pytest.skip(f"postgres not reachable: {e}")
    from app.db import apply_schema

    async with p.acquire() as conn:
        await apply_schema(conn)
        await conn.execute(TRUNCATE)
    yield p
    await p.close()


@pytest.fixture(autouse=True)
def _reset_operator_auth_limits():
    """The operator-auth throttle is process-global; a suite run is more than 10
    attempts, so every test starts from a clean window."""
    from app.exec.api import _attempts

    _attempts.clear()
    yield
    _attempts.clear()
