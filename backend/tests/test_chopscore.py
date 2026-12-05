"""Chop score: deterministic, in range, dedupes C1's intra-hour ctx funding rows."""
from datetime import UTC, datetime, timedelta

from app import tools
from app.agents import chopscore
from app.agents.persist import insert_run, set_run_chop
from app.config import settings
from app.market import store

T0 = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
V = settings.venue


def seed_funding(pool, rows):
    return store.insert_funding(pool, [(V, "BTC", ts, rate, None) for ts, rate in rows])


async def seed_min_market(pool, hours=30):
    """hours of hourly candles + alternating funding; no OI (chop tolerates missing)."""
    await store.insert_candles(pool, [
        (V, "BTC", "1h", T0 - timedelta(hours=h), "100", "102", "98",
         str(100 + (h % 3)), "10") for h in range(hours, 0, -1)])
    await seed_funding(pool, [
        (T0 - timedelta(hours=h), "0.00001" if h % 2 else "-0.00001")
        for h in range(hours, 0, -1)])


async def test_chop_deterministic_in_range_and_persisted(pool):
    await seed_min_market(pool)
    run_id = await insert_run(pool, as_of=T0, symbol="BTC", network="paper",
                              model_profile="free")
    a = await chopscore.compute(pool, run_id, "BTC", T0)
    b = await chopscore.compute(pool, run_id, "BTC", T0)
    assert a == b, "chop score is not deterministic"
    assert 0 <= float(a.score) <= 100
    assert a.formula_version == "v1"
    assert set(a.components) == {"funding_z", "oi_change_pct", "range_pct", "funding_flips"}

    await set_run_chop(pool, run_id, a)
    row = await pool.fetchrow("SELECT * FROM chop_scores WHERE run_id=$1", run_id)
    assert row is not None and row["formula_version"] == "v1"
    assert float(row["score"]) == float(a.score)


async def test_chop_formula_matches_skill_v1(pool):
    """score == clamp(30|z|/3 + 30*oi/0.10 + 20*range/0.06 + 20*flips/4, 0, 100)."""
    expected = chopscore.score_from_components(
        1.5, 0.05, 0.03, 2)  # 15 + 15 + 10 + 10 = 50
    assert abs(expected - 50.0) < 1e-9
    assert chopscore.score_from_components(99, 99, 99, 99) == 100.0  # clamped
    assert chopscore.score_from_components(0, -99, 0, 0) == 0.0     # clamped, negative oi


async def test_intra_hour_duplicate_funding_does_not_distort_z(pool):
    """C1 watch-list quirk: ctx rows repeat the on-hour rate intra-hour. Same series
    with and without the duplicates must yield an identical funding_z."""
    await seed_min_market(pool)
    run_id = await insert_run(pool, as_of=T0, symbol="BTC", network="paper",
                              model_profile="free")
    clean = await chopscore.compute(pool, run_id, "BTC", T0)

    # intra-hour duplicates of the last on-hour rate, like the live ctx feed writes
    dupes = [(T0 - timedelta(minutes=60 - m), "0.00001") for m in range(1, 55, 5)]
    await seed_funding(pool, dupes)
    dirty = await chopscore.compute(pool, run_id, "BTC", T0)

    assert dirty.funding_z == clean.funding_z, "intra-hour dups distorted funding_z"
    assert dirty.score == clean.score
    # sanity: the raw series really contains the duplicates
    raw = await tools.funding(pool, "BTC", as_of=T0)
    assert len(raw) > 30


async def test_chop_uses_only_rows_at_or_before_as_of(pool):
    await seed_min_market(pool)
    # a wild funding rate AFTER as_of that would blow up the z-score if leaked
    await seed_funding(pool, [(T0 + timedelta(hours=1), "0.5")])
    run_id = await insert_run(pool, as_of=T0, symbol="BTC", network="paper",
                              model_profile="free")
    score = await chopscore.compute(pool, run_id, "BTC", T0)
    assert abs(float(score.funding_z)) < 10, "future row leaked into the chop score"
