"""Score past decisions after the horizon elapsed — deterministic, no LLM.

For each approved, un-scored decision whose run finished_at + horizon_h <= now:
  entry  = close of the last candle <= run.as_of        (the price the trader saw)
  exit   = close of the last candle <= entry_ts + horizon_h
  pnl    = side * notional * (exit - entry) / entry
  fees   = 2 * notional * fee_bps / 10_000              (entry + exit legs)
  funding= side * notional * sum(funding rates in window)  (long pays positive funding)
  net    = pnl - fees - funding  -> decisions.pnl_usd, scored_at

Entry and exit are read via app/tools with explicit as_of values, so scoring can
never see a row outside its own window.
"""
import asyncio
import json
from datetime import datetime, timedelta
from decimal import Decimal

import asyncpg

from app import tools
from app.config import settings
from app.db import init_db


async def _due(pool: asyncpg.Pool, now: datetime) -> list[asyncpg.Record]:
    return await pool.fetch(
        """SELECT d.id, d.run_id, d.intent_id, d.final_notional, d.horizon_h,
                  r.as_of, r.symbol,
                  (SELECT ao.content FROM agent_outputs ao
                    WHERE ao.run_id = d.run_id AND ao.stage = 'intent'
                    ORDER BY ao.created_at DESC LIMIT 1) AS intent
           FROM decisions d
           JOIN runs r ON r.id = d.run_id
           WHERE d.scored_at IS NULL AND d.approved AND r.finished_at IS NOT NULL
             AND r.finished_at + make_interval(hours => d.horizon_h) <= $1""", now)


def _num(v: Decimal | float | int) -> float:
    return float(v)


def compute_outcome(*, side: str, notional: float, entry: float, exit: float,
                    funding_sum: float, fee_bps: float) -> dict[str, float]:
    sign = 1.0 if side == "buy" else -1.0
    price_pnl = sign * notional * (exit - entry) / entry
    fees = 2 * notional * fee_bps / 10_000
    funding = sign * notional * funding_sum
    return {"price_pnl": price_pnl, "fees_usd": fees, "funding_usd": funding,
            "pnl_usd": price_pnl - fees - funding}


async def score_due(pool: asyncpg.Pool, now: datetime | None = None) -> list[dict]:
    now = now or datetime.now().astimezone()
    results = []
    for d in await _due(pool, now):
        intent = d["intent"]
        if intent is None:
            continue  # no persisted intent (older/broken row): leave un-scored
        if isinstance(intent, str):  # asyncpg hands jsonb back as text
            intent = json.loads(intent)
        entry_ts = d["as_of"]
        exit_ts = entry_ts + timedelta(hours=d["horizon_h"])
        entry_rows = await tools.candles(pool, d["symbol"], as_of=entry_ts, limit=1)
        exit_rows = await tools.candles(pool, d["symbol"], as_of=exit_ts, limit=1)
        if not entry_rows or not exit_rows:
            continue  # horizon not covered by stored candles yet
        funding_rows = await tools.funding(pool, d["symbol"], as_of=exit_ts, limit=400)
        funding_sum = sum(float(r["rate"]) for r in funding_rows
                          if entry_ts < datetime.fromisoformat(r["ts"]) <= exit_ts)
        o = compute_outcome(
            side=intent["side"], notional=_num(d["final_notional"]),
            entry=float(entry_rows[-1]["close"]), exit=float(exit_rows[-1]["close"]),
            funding_sum=funding_sum, fee_bps=float(settings.fee_bps))
        await pool.execute(
            """UPDATE decisions SET pnl_usd=$2, fees_usd=$3, funding_usd=$4,
                                      scored_at=$5 WHERE id=$1""",
            d["id"], str(round(o["pnl_usd"], 8)), str(round(o["fees_usd"], 8)),
            str(round(o["funding_usd"], 8)), now)
        results.append({"decision_id": str(d["id"]), **{k: round(v, 8)
                                                        for k, v in o.items()}})
    return results


async def main_async() -> None:
    pool = await init_db()
    try:
        results = await score_due(pool)
    finally:
        await pool.close()
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    asyncio.run(main_async())
