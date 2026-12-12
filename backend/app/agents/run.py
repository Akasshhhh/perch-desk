"""CLI: python -m app.agents.run --symbol BTC --profile free [--as-of ISO] [--fake].

--fake routes every role to the deterministic FakeProvider so the full pipeline
runs offline (no LLM keys needed). Live free/paid runs use the OpenAI-compatible
adapters configured in config/models.yaml with env keys.
"""
import argparse
import asyncio
import json
from datetime import UTC, datetime

from app.agents.providers import (
    Budget,
    FakeProvider,
    ProviderSet,
    build_providers,
    load_models_config,
)
from app.agents.runner import hour_trunc, run_one
from app.db import init_db


async def main_async() -> None:
    ap = argparse.ArgumentParser(description="Run the perp agent pipeline once")
    ap.add_argument("--symbol", default="BTC", choices=["BTC", "ETH", "SOL"])
    ap.add_argument("--profile", default=None, help="free | paid (default: config model_profile)")
    ap.add_argument("--as-of", default=None, help="ISO8601; defaults to now UTC, hour-truncated")
    ap.add_argument("--fake", action="store_true", help="offline FakeProvider run")
    ap.add_argument("--config", default=None, help="models.yaml path")
    args = ap.parse_args()

    # Live runs default to NOW (not hour-truncated): the gate's freshness check
    # reads mark snapshots written intra-hour, which an hour-truncated as_of
    # would (correctly) treat as future data and always reject.
    as_of = hour_trunc(datetime.fromisoformat(args.as_of)) if args.as_of \
        else datetime.now(UTC).replace(microsecond=0)
    cfg = load_models_config(args.config)
    profile = args.profile or cfg.get("model_profile", "free")
    if args.fake:
        providers = ProviderSet({"free": FakeProvider(), "paid": FakeProvider("fake-paid")})
        budget = Budget()
    else:
        providers, budget = build_providers(cfg)

    pool = await init_db()
    try:
        outcome = await run_one(pool, args.symbol, as_of, profile, providers, budget, cfg)
    finally:
        await pool.close()

    print(json.dumps({
        "run_id": str(outcome.run_id), "symbol": args.symbol, "as_of": as_of.isoformat(),
        "profile": profile, "status": outcome.status, "pm_action": outcome.pm_action,
        "intent_id": str(outcome.intent_id) if outcome.intent_id else None,
        "gate_verdict": outcome.gate_verdict,
        "error": outcome.error, "tokens_in": budget.tokens_in,
        "tokens_out": budget.tokens_out, "cost_usd": round(budget.cost_usd, 6),
    }, indent=2))


if __name__ == "__main__":
    asyncio.run(main_async())
