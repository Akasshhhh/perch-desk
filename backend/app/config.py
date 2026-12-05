"""App configuration. No secrets here — keys arrive via env in later slices."""
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    database_url: str = "postgresql+asyncpg://desk:desk@localhost:5432/desk"
    venue: str = "hyperliquid"
    symbols: list[str] = ["BTC", "ETH", "SOL"]
    network: str = "paper"

    # C2: decision outcome scoring — horizon and fee assumptions, env-overridable.
    decision_horizon_h: int = 24
    fee_bps: str = "7"  # per fill leg; scoring charges entry + exit

    # Public mainnet market data endpoints — read-only, no key, used in every mode.
    hl_rest_url: str = "https://api.hyperliquid.xyz"
    hl_ws_url: str = "wss://api.hyperliquid.xyz/ws"

    # Free RSS source, no API key. CoinDesk RSS is bot-challenge-blocked for scripts.
    news_rss_url: str = "https://cointelegraph.com/rss"

    model_config = {"env_prefix": ""}


settings = Settings()
