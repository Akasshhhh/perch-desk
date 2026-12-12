"""DB writes for runs/agent_outputs/chop_scores/decisions + the pm_memory read.
Money/size stay Decimal in Python and land as strings in jsonb (never float)."""
import json
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import asyncpg

from app.agents.providers import Usage
from app.config import settings
from app.contracts import ChopScore


def _j(v: Any) -> str:
    return json.dumps(v, default=str)


async def insert_run(pool: asyncpg.Pool, *, as_of, symbol: str, network: str,
                     model_profile: str, run_id: UUID | None = None,
                     status: str = "running") -> UUID:
    """Insert the run row. `run_id`/`status` are optional so a caller that must
    return the id before the pipeline starts (the API) can pre-create it."""
    async with pool.acquire() as conn:
        return await conn.fetchval(
            """INSERT INTO runs (id, as_of, symbol, network, model_profile, status)
               VALUES (coalesce($5, gen_random_uuid()), $1, $2, $3, $4, $6)
               RETURNING id""",
            as_of, symbol, network, model_profile, run_id, status)


async def finish_run(pool: asyncpg.Pool, run_id: UUID, *, status: str,
                     tokens_in: int, tokens_out: int, cost_usd: Decimal,
                     error: str | None = None) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            """UPDATE runs SET status=$2, tokens_in=$3, tokens_out=$4, cost_usd=$5,
               finished_at=now(), error=$6 WHERE id=$1""",
            run_id, status, tokens_in, tokens_out, cost_usd, error)


async def set_run_chop(pool: asyncpg.Pool, run_id: UUID, score: ChopScore) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO chop_scores (run_id, symbol, as_of, score, components,
                                        formula_version)
               VALUES ($1,$2,$3,$4,$5,$6)
               ON CONFLICT (run_id, symbol) DO UPDATE SET score=EXCLUDED.score,
                 as_of=EXCLUDED.as_of, components=EXCLUDED.components,
                 formula_version=EXCLUDED.formula_version""",
            score.run_id, score.symbol, score.as_of, score.score,
            _j(score.components), score.formula_version)
        await conn.execute("UPDATE runs SET chop_score=$2 WHERE id=$1",
                           run_id, score.score)


async def insert_agent_output(pool: asyncpg.Pool, run_id: UUID, *, role: str, stage: str,
                              model: str, content: dict, usage: Usage) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO agent_outputs
               (run_id, role, stage, model, content, tokens_in, tokens_out, cost_usd)
               VALUES ($1,$2,$3,$4,$5,$6,$7,$8)""",
            run_id, role, stage, model, _j(content),
            usage.tokens_in, usage.tokens_out, str(usage.cost_usd))


async def insert_decision(pool: asyncpg.Pool, run_id: UUID, *, intent_id: UUID | None,
                          approved: bool, action: str, final_notional: Decimal | None,
                          reasons: list[str]) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO decisions
               (run_id, intent_id, approved, action, final_notional, reasons, horizon_h)
               VALUES ($1,$2,$3,$4,$5,$6,$7)""",
            run_id, intent_id, approved, action, final_notional, _j(reasons),
            settings.decision_horizon_h)


async def pm_memory(pool: asyncpg.Pool, symbol: str, limit: int = 10) -> list[dict]:
    """Recent scored decisions with outcomes — the PM's past-decision memory."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT symbol, action, final_notional, pnl_usd, fees_usd, funding_usd,
                      horizon_h, scored_at FROM pm_memory WHERE symbol=$1 LIMIT $2""",
            symbol, limit)
    return [{k: (str(r[k]) if isinstance(r[k], Decimal) else
                 r[k].isoformat() if hasattr(r[k], "isoformat") else r[k])
             for k in r.keys()} for r in rows]


def new_intent_id() -> UUID:
    return uuid4()
