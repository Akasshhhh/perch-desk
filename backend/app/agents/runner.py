"""One run: compute chop score -> gather point-in-time data -> walk the graph ->
persist runs/chop_scores/decisions -> gate the final intent -> open the
approval ticket. Budget and stage failures end the run cleanly.

The gate runs only here, after the PM — no agent stage can call it, and no
order may exist without a persisted verdict.
"""
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from uuid import UUID

import asyncpg

from app import alerts, logs, tools
from app.agents import chopscore, persist
from app.agents.graph import BudgetExceeded, StageError, build_graph, initial_state
from app.agents.providers import Budget, ProviderSet, build_providers, load_models_config
from app.config import settings
from app.risk import approvals
from app.risk.gate import gate
from app.risk.limits import load_limits


@dataclass
class RunOutcome:
    run_id: UUID
    status: str
    intent_id: UUID | None
    pm_action: str | None
    error: str | None
    gate_verdict: str | None = None


def hour_trunc(dt: datetime) -> datetime:
    return dt.replace(minute=0, second=0, microsecond=0)


RISK_KEYS = (
    "max_order_notional_usd", "max_position_per_symbol_usd",
    "max_total_exposure_usd", "max_leverage", "max_daily_loss_usd",
    "price_band_pct", "mode",
)


def risk_context(network: str, mark=None) -> dict:
    """The active network's enforced limits as DATA for the sizing roles.

    Live blocker: the trader/PM proposed $6000 -> $4500 on a network whose cap was
    $2000, because neither ever saw a limit. Same `load_limits` config the gate
    reads — this only tells the model the cap, it never clamps: the gate stays the
    authority, so a model that ignores this still gets rejected.
    """
    limits = load_limits(network)
    out = {"network": network, **{k: str(getattr(limits, k)) for k in RISK_KEYS}}
    if mark is not None and Decimal(str(mark)) > 0:
        out["max_size_at_target_mark"] = str(
            (limits.max_order_notional_usd / Decimal(str(mark)))
            .quantize(Decimal("0.000001")))
    return out


async def gather_data(pool: asyncpg.Pool, symbol: str, as_of: datetime,
                      chop_json: dict, network: str | None = None) -> dict:
    """Every read goes through app/tools with the run's as_of — no look-ahead.

    Candles/funding/OI stay MAINNET context in every mode, but `target_mark` is the
    mark of the network the order targets, and the trader's price levels are grounded
    on it: a stop derived from a mainnet close sits where the testnet book never
    traded (live: a 1% stop fired on placement). testnet/mainnet `latest_close` IS
    the target mark; paper keeps the candle close (the paper venue fills on marks).
    `risk` is that network's limit set, so the sizing roles see the cap they are
    actually judged against.
    """
    network = network or settings.network
    candles = await tools.candles(pool, symbol, as_of=as_of, limit=48)
    target = await tools.latest_mark(pool, symbol, as_of=as_of, network=network)
    memory = await persist.pm_memory(pool, symbol)
    if network in ("testnet", "mainnet") and target is not None:
        latest_close = target["mark_price"]
    else:
        latest_close = candles[-1]["close"] if candles else None
    return {
        "network": network,
        "risk": risk_context(network, latest_close),
        "target_mark": target,
        "candles": candles,
        "funding": await tools.funding(pool, symbol, as_of=as_of, limit=48),
        "oi": await tools.open_interest(pool, symbol, as_of=as_of, limit=24),
        "marks": await tools.mark_prices(pool, symbol, as_of=as_of, limit=12),
        "news": await tools.news(pool, as_of=as_of, symbols=[symbol], limit=10),
        "chop": chop_json,
        "latest_close": latest_close,
        "memory": memory,
    }


async def run_one(pool: asyncpg.Pool, symbol: str, as_of: datetime,
                  profile: str = "free", providers: ProviderSet | None = None,
                  budget: Budget | None = None, cfg: dict | None = None,
                  run_id: UUID | None = None) -> RunOutcome:
    """One run. `run_id` lets a caller that already created the row (the API's
    background run) reuse it instead of inserting a second one."""
    cfg = cfg if cfg is not None else load_models_config()
    if providers is None or budget is None:
        p, b = build_providers(cfg)
        providers, budget = providers or p, budget or b
    # Apply the run's profile to provider resolution (config per-role overrides win).
    providers.default_profile = profile if profile in providers.base else "free"
    if run_id is None:
        run_id = await persist.insert_run(
            pool, as_of=as_of, symbol=symbol, network=settings.network,
            model_profile=profile)
    else:
        await pool.execute("UPDATE runs SET status='running' WHERE id=$1", run_id)
    logs.bind(network=settings.network, run_id=run_id)
    status: str = "failed"
    error: str | None = None
    intent_id: UUID | None = None
    pm_action: str | None = None
    gate_verdict: str | None = None
    try:
        # Ground the run on the TARGET network's marks up front (public /info, no
        # keys) so the gate checks what this run saw, not whatever a manual
        # `make testnet-data` last left behind. Paper uses the mainnet marks.
        if settings.network in ("testnet", "mainnet"):
            from app.market.network_marks import snapshot_safe

            await snapshot_safe(pool, settings.network, [symbol], ts=as_of)
        chop = await chopscore.compute(pool, run_id, symbol, as_of)
        await persist.set_run_chop(pool, run_id, chop)
        data = await gather_data(pool, symbol, as_of, {
            "score": str(chop.score), "components": chop.components,
            "formula_version": chop.formula_version}, network=settings.network)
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
            # gate the final intent (deterministic, audited, pass AND reject both
            # persisted). A PM-rejected intent is gated for the record but never
            # opens an approval ticket.
            verdict = await gate(pool, intent)
            gate_verdict = verdict.verdict
            if verdict.verdict == "pass" and pm.action != "reject":
                await approvals.create_pending(pool, verdict)
                # Auto is explicit opt-in per network: with no ticket to wait on,
                # the executor runs now — and re-checks the PM and the gate itself.
                if verdict.mode == "auto":
                    from app.exec.runner import execute_after_pass

                    await execute_after_pass(pool, intent)
            status = "completed"
        else:
            status = "no_trade"
    except BudgetExceeded as e:
        status, error = "budget_exceeded", f"{type(e).__name__}: {e}"
    except StageError as e:
        status, error = "failed", f"{type(e).__name__}: {e}"
    except Exception as e:  # gate/persist errors end the run with the type recorded
        # Some exceptions (httpx.ReadTimeout) have an empty str(); keep the type.
        status, error = "failed", f"{type(e).__name__}: {e}".strip()
    finally:
        await persist.finish_run(pool, run_id, status=status,
                                 tokens_in=budget.tokens_in, tokens_out=budget.tokens_out,
                                 cost_usd=Decimal(str(round(budget.cost_usd, 6))),
                                 error=error)
        if status == "failed":
            await alerts.notify("pipeline_failure", f"{symbol} run failed",
                                run=str(run_id), network=settings.network,
                                error=(error or "")[:400])
    return RunOutcome(run_id, status, intent_id, pm_action, error, gate_verdict)


__all__ = ["RISK_KEYS", "RunOutcome", "gather_data", "hour_trunc", "risk_context", "run_one"]
