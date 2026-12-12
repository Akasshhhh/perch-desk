"""Typed contracts from docs/CONTRACTS.md. Enums + OrderIntent + ChopScore + the
structured-output models every agent role must emit. Field names are canonical —
do not rename. Money/size are Decimal, serialized as strings in JSON.
"""
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, model_validator


class Network(StrEnum):
    PAPER = "paper"
    TESTNET = "testnet"
    MAINNET = "mainnet"


class Side(StrEnum):
    BUY = "buy"
    SELL = "sell"


class OrderType(StrEnum):
    MARKET = "market"
    LIMIT = "limit"


class TimeInForce(StrEnum):
    GTC = "Gtc"
    IOC = "Ioc"
    ALO = "Alo"


class RunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    NO_TRADE = "no_trade"
    BUDGET_EXCEEDED = "budget_exceeded"
    FAILED = "failed"


class GateMode(StrEnum):
    APPROVAL = "approval"
    AUTO = "auto"


class OrderState(StrEnum):
    INTENT = "intent"
    CHECKED = "checked"
    SUBMITTED = "submitted"
    ACKNOWLEDGED = "acknowledged"
    PARTIALLY_FILLED = "partially_filled"
    FILLED = "filled"
    CANCELLED = "cancelled"
    REJECTED = "rejected"
    EXPIRED = "expired"


class OrderIntent(BaseModel):
    intent_id: UUID
    run_id: UUID
    as_of: datetime
    symbol: Literal["BTC", "ETH", "SOL"]
    side: Side
    notional_usd: Decimal = Field(gt=0)
    order_type: OrderType
    limit_price: Decimal | None = None
    leverage: Decimal = Field(ge=1, le=20)
    stop_loss: Decimal                    # mandatory on opening orders
    take_profit: Decimal | None = None
    reduce_only: bool = False
    time_in_force: TimeInForce = TimeInForce.GTC
    thesis: str = Field(min_length=10)
    invalidation: str = Field(min_length=10)


class ChopScore(BaseModel):
    run_id: UUID
    symbol: str
    as_of: datetime
    score: Decimal = Field(ge=0, le=100)
    funding_z: Decimal
    oi_change_pct: Decimal
    range_pct: Decimal
    funding_flips: int
    components: dict[str, float]
    formula_version: str = "v1"


class GateCheck(BaseModel):
    """One limit evaluation: observed vs limit, pass/fail, and the reject reason."""

    name: str
    ok: bool
    observed: str
    limit: str
    reason: str | None = None


class GateVerdict(BaseModel):
    """Deterministic gate output — persisted for BOTH pass and reject. `checked`
    is the only state an order may reach with a pass verdict on record."""

    verdict_id: UUID
    intent_id: UUID
    run_id: UUID
    network: Network
    mode: GateMode
    verdict: Literal["pass", "reject"]
    checks: list[GateCheck]
    reasons: list[str] = []
    created_at: datetime
    # The exact market data the gate evaluated. The executor (paper fills) and the
    # latency sample read these — never a fresh "latest" lookup at submit time.
    mark_price: Decimal | None = None
    data_ts: datetime | None = None


class OrderView(BaseModel):
    """The order row the API returns. Decimal stays a string in JSON."""

    id: UUID
    network: Network
    symbol: str
    side: Side
    state: OrderState
    size: Decimal
    price: Decimal | None
    stop_price: Decimal | None
    cloid: str
    venue_oid: str | None
    latency_ms: int | None


# --- structured outputs per pipeline role ---

class AnalystReport(BaseModel):
    role: str
    summary: str = Field(min_length=10)
    signals: list[str] = []
    bias: Literal["bullish", "bearish", "neutral"]
    confidence: int = Field(ge=0, le=100)


class DebateTurn(BaseModel):
    side: Literal["bull", "bear"]
    argument: str = Field(min_length=10)
    key_evidence: list[str] = []


class JudgeVerdict(BaseModel):
    """`no_view` is allowed but never the default: reasons are mandatory for it."""
    side: Literal["bull", "bear", "no_view"]
    reasons: list[str] = Field(min_length=1)


class TraderPlan(BaseModel):
    """The LLM fills only the trade fields; code stamps intent_id/run_id/as_of/symbol."""
    action: Literal["order", "no_trade"]
    reason: str | None = None
    side: Side | None = None
    notional_usd: Decimal | None = Field(default=None, gt=0)
    order_type: OrderType | None = None
    limit_price: Decimal | None = None
    leverage: Decimal | None = Field(default=None, ge=1, le=20)
    stop_loss: Decimal | None = None
    take_profit: Decimal | None = None
    reduce_only: bool = False
    time_in_force: TimeInForce = TimeInForce.GTC
    thesis: str | None = None
    invalidation: str | None = None

    @model_validator(mode="after")
    def _order_needs_trade_fields(self) -> "TraderPlan":
        if self.action == "order":
            missing = [f for f in ("side", "notional_usd", "order_type", "leverage",
                                    "stop_loss", "thesis", "invalidation")
                        if getattr(self, f) is None]
            if missing:
                raise ValueError(f"action=order but missing: {missing}")
        return self


class RiskStance(BaseModel):
    stance: Literal["aggressive", "neutral", "conservative"]
    verdict: Literal["support", "resize", "reject"]
    suggested_notional_usd: Decimal | None = Field(default=None, gt=0)
    reasons: list[str] = []


class PMDecision(BaseModel):
    action: Literal["approve", "resize", "reject"]
    final_notional_usd: Decimal | None = Field(default=None, gt=0)
    reasons: list[str] = []

    @model_validator(mode="after")
    def _reject_has_no_notional(self) -> "PMDecision":
        if self.action == "reject" and self.final_notional_usd is not None:
            raise ValueError("reject must not carry a final_notional_usd")
        if self.action != "reject" and self.final_notional_usd is None:
            raise ValueError(f"{self.action} requires final_notional_usd")
        return self


SCHEMAS_BY_ROLE: dict[str, type[BaseModel]] = {
    "market_analyst": AnalystReport, "derivs_analyst": AnalystReport,
    "news_analyst": AnalystReport, "bull": DebateTurn, "bear": DebateTurn,
    "judge": JudgeVerdict, "trader": TraderPlan, "risk_aggressive": RiskStance,
    "risk_neutral": RiskStance, "risk_conservative": RiskStance, "pm": PMDecision,
}
