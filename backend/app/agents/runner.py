"""One run: compute chop score -> gather point-in-time data -> walk the graph ->
persist runs/chop_scores/decisions. Budget and stage failures end the run cleanly.

No gate here (that is C3): the PM decision is advisory and persisted as such.
"""
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from uuid import UUID

import asyncpg

from app import tools
from app.agents import chopscore, persist
from app.agents.graph import BudgetExceeded, StageError, build_graph, initial_state
from app.agents.providers import Budget, ProviderSet, build_providers, load_models_config
from app.config import settings


@dataclass
class RunOutcome:
    run_id: UUID
    status: str
    intent_id: UUID | None
    pm_action: str | None
    error: str | None


def hour_trunc(dt: datetime) -> datetime:
    return dt.replace(minute=0, second=0, microsecond=0)


async def gather_data(pool: asyncpg.Pool, symbol: str, as_of: datetime,
                      chop_json: dict) -> dict:
    """Every read goes through app/tools with the run's as_of — no look-ahead."""
    candles = await tools.candles(pool, symbol, as_of=as_of, limit=168)
    memory = await persist.pm_memory(pool, symbol)
    return {
        "candles": candles,
        "funding": await tools.funding(pool, symbol, as_of=as_of, limit=168),
        "oi": await tools.open_interest(pool, symbol, as_of=as_of, limit=48),
        "marks": await tools.mark_prices(pool, symbol, as_of=as_of, limit=24),
        "news": await tools.news(pool, as_of=as_of, symbols=[symbol], limit=50),
        "chop": chop_json,
        "latest_close": candles[-1]["close"] if candles else None,
        "memory": memory,
    }


async def run_one(pool: asyncpg.Pool, symbol: str, as_of: datetime,
                  profile: str = "free", providers: ProviderSet | None = None,
                  budget: Budget | None = None, cfg: dict | None = None) -> RunOutcome:
    cfg = cfg if cfg is not None else load_models_config()
    if providers is None or budget is None:
        p, b = build_providers(cfg)
        providers, budget = providers or p, budget or b
    run_id = await persist.insert_run(
        pool, as_of=as_of, symbol=symbol, network=settings.network, model_profile=profile)
    status: str = "failed"
    error: str | None = None
    intent_id: UUID | None = None
    pm_action: str | None = None
    try:
        chop = await chopscore.compute(pool, run_id, symbol, as_of)
        await persist.set_run_chop(pool, run_id, chop)
        data = await gather_data(pool, symbol, as_of, {
            "score": str(chop.score), "components": chop.components,
            "formula_version": chop.formula_version})
        graph = build_graph(pool, run_id, providers, budget)
        final = await graph.ainvoke(initial_state(symbol, as_of, data), {"recursion_limit": 50})
        intent = final["intent"]
        pm = final["pm"]
        if intent is not None and pm is not None:
            intent_id = intent.intent_id
            pm_action = pm.action
            await persist.insert_decision(
                pool, run_id, intent_id=intent.intent_id, approved=pm.action != "reject",
                action=pm.action, final_notional=pm.final_notional_usd, reasons=pm.reasons)
            status = "completed"
        else:
            status = "no_trade"
    except BudgetExceeded as e:
        status, error = "budget_exceeded", str(e)
    except StageError as e:
        status, error = "failed", str(e)
    finally:
        await persist.finish_run(pool, run_id, status=status,
                                 tokens_in=budget.tokens_in, tokens_out=budget.tokens_out,
                                 cost_usd=Decimal(str(round(budget.cost_usd, 6))),
                                 error=error)
    return RunOutcome(run_id, status, intent_id, pm_action, error)


__all__ = ["RunOutcome", "gather_data", "hour_trunc", "run_one"]
