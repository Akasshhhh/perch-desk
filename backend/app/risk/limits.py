"""The active network's risk limits. config/risk.<network>.yaml is the ONLY
source: no function argument, env var, or API call can override or raise a
limit. The dataclass is frozen so nothing can patch a loaded limit in flight."""
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import yaml

from app.config import settings
from app.contracts import GateMode

CONFIG_DIR = Path(__file__).resolve().parents[3] / "config"


@dataclass(frozen=True)
class RiskLimits:
    symbol_allowlist: tuple[str, ...]
    max_order_notional_usd: Decimal
    max_position_per_symbol_usd: Decimal
    max_total_exposure_usd: Decimal
    max_leverage: Decimal
    max_daily_loss_usd: Decimal
    price_band_pct: Decimal
    max_data_age_seconds: int
    require_stop_on_open: bool
    mode: GateMode
    locked: bool = False


def load_limits(network: str | None = None, path: str | Path | None = None) -> RiskLimits:
    """Load one network's limits; defaults to the ACTIVE network from settings.
    `path` exists only so tests can point at a fixture file — the gate itself
    never passes it."""
    net = network or settings.network
    p = Path(path) if path else CONFIG_DIR / f"risk.{net}.yaml"
    raw = yaml.safe_load(p.read_text()) or {}
    return RiskLimits(
        symbol_allowlist=tuple(raw["symbol_allowlist"]),
        max_order_notional_usd=Decimal(str(raw["max_order_notional_usd"])),
        max_position_per_symbol_usd=Decimal(str(raw["max_position_per_symbol_usd"])),
        max_total_exposure_usd=Decimal(str(raw["max_total_exposure_usd"])),
        max_leverage=Decimal(str(raw["max_leverage"])),
        max_daily_loss_usd=Decimal(str(raw["max_daily_loss_usd"])),
        price_band_pct=Decimal(str(raw["price_band_pct"])),
        max_data_age_seconds=int(raw["max_data_age_seconds"]),
        require_stop_on_open=bool(raw["require_stop_on_open"]),
        mode=GateMode(raw["mode"]),
        locked=bool(raw.get("locked", False)),
    )
