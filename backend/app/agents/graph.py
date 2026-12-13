"""LangGraph pipeline: 3 parallel analysts -> bounded bull/bear debate -> judge ->
trader (typed OrderIntent or explicit no-trade) -> 3-stance risk debate -> PM.

Nodes are pure: they read data slices from state, call one provider role through
`call` (which enforces the budget, validates output, and persists every stage
into agent_outputs). All data entered state via app/tools with the run's as_of —
nodes never touch the DB, so no look-ahead can enter a prompt.
"""
import operator
from datetime import datetime
from typing import Annotated, TypedDict
from uuid import UUID

import asyncpg
from langgraph.graph import END, START, StateGraph

from app.agents import persist, prompts
from app.agents.providers import Budget, BudgetExceeded, ProviderSet, StageError, Usage
from app.contracts import (
    AnalystReport,
    DebateTurn,
    JudgeVerdict,
    OrderIntent,
    PMDecision,
    RiskStance,
    TraderPlan,
)

DEBATE_ROUNDS = 2  # bounded: bull + bear per round
PRICE_BAND = 0.50   # intent prices must sit within +/-50% of the latest close


class RunState(TypedDict):
    symbol: str
    as_of: datetime
    data: dict
    market_report: AnalystReport | None
    derivs_report: AnalystReport | None
    news_report: AnalystReport | None
    turns: Annotated[list[DebateTurn], operator.add]
    debate_round: int
    judge: JudgeVerdict | None
    trader: TraderPlan | None
    intent: OrderIntent | None
    stances: Annotated[list[RiskStance], operator.add]
    pm: PMDecision | None


class StageCaller:
    """One call = one budgeted, validated, persisted agent stage."""

    def __init__(self, pool: asyncpg.Pool, run_id: UUID, providers: ProviderSet,
                 budget: Budget):
        self.pool, self.run_id, self.providers, self.budget = pool, run_id, providers, budget

    async def __call__(self, role: str, stage: str, data: dict):
        self.budget.check()  # raise BEFORE the call: the run ends clean, never mid-flight
        provider = self.providers.for_role(role)
        model, usage = await provider.complete(
            role, prompts.SCHEMAS[role], prompts.system_prompt(role),
            prompts.user_context(data))
        # persist BEFORE charging the budget: a sibling's budget raise cancels
        # in-flight tasks, and a stage that finished must never lose its row.
        await persist.insert_agent_output(
            self.pool, self.run_id, role=role, stage=stage,
            model=provider.model, content=model.model_dump(), usage=usage)
        self.budget.add(usage)
        return model


def _chop_data(data: dict) -> dict:
    return {"score": data["chop"]["score"], "components": data["chop"]["components"],
            "formula_version": data["chop"]["formula_version"]}


def build_graph(pool: asyncpg.Pool, run_id: UUID, providers: ProviderSet,
                budget: Budget) -> StateGraph:
    call = StageCaller(pool, run_id, providers, budget)

    async def analyst_market(state: RunState) -> dict:
        d = state["data"]
        r = await call("market_analyst", "analyst",
                       {"candles": d["candles"][-72:], "chop": _chop_data(d),
                        "latest_close": d["latest_close"], "network": d["network"],
                        "target_mark": d["target_mark"], "as_of": state["as_of"]})
        return {"market_report": r}

    async def analyst_derivs(state: RunState) -> dict:
        d = state["data"]
        r = await call("derivs_analyst", "analyst",
                       {"funding": d["funding"][-168:], "open_interest": d["oi"],
                        "mark_prices": d["marks"], "chop": _chop_data(d),
                        "as_of": state["as_of"]})
        return {"derivs_report": r}

    async def analyst_news(state: RunState) -> dict:
        d = state["data"]
        r = await call("news_analyst", "analyst",
                       {"news": d["news"], "chop": _chop_data(d), "as_of": state["as_of"]})
        return {"news_report": r}

    def _reports(state: RunState) -> dict:
        return {k: state[k].model_dump() for k in
                ("market_report", "derivs_report", "news_report")}

    async def debate(state: RunState) -> dict:
        role = "bull" if state["debate_round"] % 2 == 0 else "bear"
        turn = await call(role, f"debate_r{state['debate_round'] // 2 + 1}",
                          {"reports": _reports(state),
                           "turns_so_far": [t.model_dump() for t in state["turns"]],
                           "chop": _chop_data(state["data"])})
        return {"turns": [turn], "debate_round": state["debate_round"] + 1}

    async def judge(state: RunState) -> dict:
        v = await call("judge", "judge",
                       {"reports": _reports(state),
                        "turns": [t.model_dump() for t in state["turns"]],
                        "chop": _chop_data(state["data"])})
        return {"judge": v}

    def _grounded(plan: TraderPlan, close: float) -> bool:
        for p in (plan.stop_loss, plan.take_profit, plan.limit_price):
            if p is not None and abs(float(p) - close) > PRICE_BAND * close:
                return False
        return True

    async def trader(state: RunState) -> dict:
        d = state["data"]
        ctx = {"reports": _reports(state), "judge": state["judge"].model_dump(),
               "chop": _chop_data(d), "latest_close": d["latest_close"],
               "network": d["network"], "target_mark": d["target_mark"],
               "risk": d["risk"],
               "market_context": (
                   "candles and funding are MAINNET context; the order levels "
                   "(limit_price, stop_loss, take_profit) must be grounded on "
                   "target_mark, the mark of the network this order targets"),
               "memory": d["memory"], "as_of": state["as_of"]}
        plan = await call("trader", "trader", ctx)
        if plan.action == "no_trade":
            return {"trader": plan, "intent": None}
        close = float(d["latest_close"])
        if not _grounded(plan, close):
            # the raw model reply stays persisted as an audit trail; the downgrade
            # gets its own row so the run's actual outcome is explicit.
            downgrade = TraderPlan(
                action="no_trade",
                reason=(f"intent prices not within {PRICE_BAND:.0%} of the latest close; "
                        "not grounded in stored market data"))
            await persist.insert_agent_output(
                pool, run_id, role="trader", stage="no_trade",
                model=providers.for_role("trader").model,
                content=downgrade.model_dump(), usage=Usage())
            return {"trader": downgrade, "intent": None}
        intent = OrderIntent(
            intent_id=persist.new_intent_id(), run_id=run_id, as_of=state["as_of"],
            symbol=state["symbol"], side=plan.side, notional_usd=plan.notional_usd,
            order_type=plan.order_type, limit_price=plan.limit_price,
            leverage=plan.leverage, stop_loss=plan.stop_loss,
            take_profit=plan.take_profit, reduce_only=plan.reduce_only,
            time_in_force=plan.time_in_force, thesis=plan.thesis,
            invalidation=plan.invalidation)
        await persist.insert_agent_output(
            pool, run_id, role="trader", stage="intent",
            model=providers.for_role("trader").model, content=intent.model_dump(),
            usage=Usage())
        return {"trader": plan, "intent": intent}

    def _risk_node(stance: str):
        async def node(state: RunState) -> dict:
            s = await call(f"risk_{stance}", "risk",
                           {"intent": state["intent"].model_dump(),
                            "judge": state["judge"].model_dump(),
                            "chop": _chop_data(state["data"]),
                            "risk": state["data"]["risk"],
                            "memory": state["data"]["memory"]})
            return {"stances": [s]}
        return node

    async def pm(state: RunState) -> dict:
        d = await call("pm", "pm",
                       {"intent": state["intent"].model_dump(),
                        "stances": [s.model_dump() for s in state["stances"]],
                        "memory": state["data"]["memory"],
                        "network": state["data"]["network"],
                        "risk": state["data"]["risk"],
                        "chop": _chop_data(state["data"])})
        # The PM is the final sizing authority: a resize must flow into the intent
        # that the gate sees (C3) — not just into the decisions row.
        if d.action == "resize" and d.final_notional_usd is not None:
            state["intent"].notional_usd = d.final_notional_usd
            await persist.insert_agent_output(
                pool, run_id, role="pm", stage="intent_resized",
                model=providers.for_role("pm").model,
                content={"intent_id": str(state["intent"].intent_id),
                         "final_notional_usd": str(d.final_notional_usd)},
                usage=Usage())
        return {"pm": d, "intent": state["intent"]}

    def debate_next(state: RunState) -> str:
        return "debate" if state["debate_round"] < DEBATE_ROUNDS * 2 else "judge"

    def trader_next(state: RunState) -> list[str]:
        if state["intent"] is None:
            return [END]
        return ["risk_aggressive", "risk_neutral", "risk_conservative"]

    g: StateGraph = StateGraph(RunState)
    g.add_node("analyst_market", analyst_market)
    g.add_node("analyst_derivs", analyst_derivs)
    g.add_node("analyst_news", analyst_news)
    g.add_node("debate", debate)
    g.add_node("judge", judge)
    g.add_node("trader", trader)
    g.add_node("risk_aggressive", _risk_node("aggressive"))
    g.add_node("risk_neutral", _risk_node("neutral"))
    g.add_node("risk_conservative", _risk_node("conservative"))
    g.add_node("pm", pm)
    for n in ("analyst_market", "analyst_derivs", "analyst_news"):
        g.add_edge(START, n)
        g.add_edge(n, "debate")
    g.add_conditional_edges("debate", debate_next, ["debate", "judge"])
    g.add_edge("judge", "trader")
    g.add_conditional_edges("trader", trader_next,
                            ["risk_aggressive", "risk_neutral", "risk_conservative", END])
    g.add_edge(["risk_aggressive", "risk_neutral", "risk_conservative"], "pm")
    g.add_edge("pm", END)
    return g.compile()


def initial_state(symbol: str, as_of: datetime, data: dict) -> RunState:
    return {"symbol": symbol, "as_of": as_of, "data": data,
            "market_report": None, "derivs_report": None, "news_report": None,
            "turns": [], "debate_round": 0, "judge": None, "trader": None,
            "intent": None, "stances": [], "pm": None}


__all__ = ["DEBATE_ROUNDS", "BudgetExceeded", "StageError", "build_graph", "initial_state"]
