"""App configuration. No secrets here — keys arrive via env in later slices."""
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    database_url: str = "postgresql+asyncpg://desk:desk@localhost:5432/desk"
    venue: str = "hyperliquid"
    symbols: list[str] = ["BTC", "ETH", "SOL"]

    # Public mainnet market data endpoints — read-only, no key, used in every mode.
    hl_rest_url: str = "https://api.hyperliquid.xyz"
    hl_ws_url: str = "wss://api.hyperliquid.xyz/ws"

    # Free RSS source, no API key. CoinDesk RSS is bot-challenge-blocked for scripts.
    news_rss_url: str = "https://cointelegraph.com/rss"

    model_config = {"env_prefix": ""}


settings = Settings()
