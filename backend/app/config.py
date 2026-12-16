"""App configuration. No secrets here — keys arrive via env, loaded from .env."""
from dotenv import load_dotenv
from pydantic_settings import BaseSettings

# Load .env before Settings and the provider adapters read os.environ.
# override=False keeps real shell/CI env winning over the file.
load_dotenv(override=False)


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

    # C4: per-network venue endpoints. Keys are read ONLY for the active network
    # (app/exec/venue.py::load_credentials) and never logged.
    hl_testnet_rest_url: str = "https://api.hyperliquid-testnet.xyz"
    hl_mainnet_rest_url: str = "https://api.hyperliquid.xyz"

    # C4: paper fill model — deterministic fee + slippage in bps, no live mark read.
    paper_fee_bps: str = "7"
    paper_slippage_bps: str = "5"

    # C4: a bound on one SDK venue call. Live, a single submit hung for 13 minutes
    # with the row `submitted` and nothing else happening; past this many seconds the
    # adapter gives up waiting and hands the caller a conservative recovery.
    venue_submit_timeout_s: float = 30

    # Alerts: one Discord/Slack-compatible webhook. Empty = alerts disabled.
    alert_webhook_url: str = ""

    # C4: operator-only surfaces. No password configured = no unlock possible.
    operator_password: str = ""
    mainnet_unlock_ttl_min: int = 60

    # C5: approving a ticket in the web UI also runs execute_approved immediately
    # (it still re-gates, claims the ticket, and obeys kill/network/mainnet locks).
    # Set false to leave the ticket merely approved for CLI execution.
    auto_execute_on_approve: bool = True

    # Free RSS source, no API key. CoinDesk RSS is bot-challenge-blocked for scripts.
    news_rss_url: str = "https://cointelegraph.com/rss"

    model_config = {"env_prefix": ""}


settings = Settings()
