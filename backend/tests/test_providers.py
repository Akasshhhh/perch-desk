"""Offline tests for the real adapter + config wiring. httpx.MockTransport only —
no network, no keys."""
import httpx
import pytest

from app.agents.providers import OpenAICompatProvider, build_providers, load_models_config
from app.contracts import JudgeVerdict


def compat_client(responses: list[str]) -> OpenAICompatProvider:
    """Adapter whose /chat/completions serves the canned texts in order."""
    calls = iter(responses)

    def handler(request: httpx.Request) -> httpx.Response:
        body = {"choices": [{"message": {"content": next(calls)}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5}}
        return httpx.Response(200, json=body)

    p = OpenAICompatProvider("https://mock.local", "test-model", api_key="sk-test",
                             cost_per_1k_in=0.5, cost_per_1k_out=1.5)
    p._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return p


async def test_compat_adapter_repairs_malformed_then_validates():
    p = compat_client(["```json\n{\"side\": \"bull\", \"reasons\": [\"a\"]}\n```"])
    v, usage = await p.complete("judge", JudgeVerdict, "sys", "ctx")
    assert isinstance(v, JudgeVerdict) and v.side == "bull"
    assert usage.tokens_in == 10 and usage.tokens_out == 5
    assert usage.cost_usd == pytest.approx(10 / 1000 * 0.5 + 5 / 1000 * 1.5)
    await p.close()


async def test_compat_adapter_repair_loop_recovers_then_fails_cleanly():
    p = compat_client(["no json here at all",
                       '{"side": "bear", "reasons": ["b"]}'])
    v, usage = await p.complete("judge", JudgeVerdict, "sys", "ctx")
    assert v.side == "bear"
    assert usage.tokens_in == 20 and usage.tokens_out == 10  # both attempts charged

    p2 = compat_client(["{broken", "{still broken", "{never works"])
    from app.agents.providers import StageError
    with pytest.raises(StageError):
        await p2.complete("judge", JudgeVerdict, "sys", "ctx")
    await p.close()
    await p2.close()


async def test_build_providers_env_resolution_and_role_override(monkeypatch):
    monkeypatch.setenv("FREE_LLM_BASE_URL", "http://free.local/v1")
    monkeypatch.setenv("FREE_LLM_MODEL", "free-model")
    monkeypatch.setenv("PAID_LLM_MODEL", "paid-model")
    cfg = {"model_profile": "paid", "profiles": {
        "free": {"adapter": "openai_compat", "base_url_env": "FREE_LLM_BASE_URL",
                 "model_env": "FREE_LLM_MODEL", "key_env": "FREE_LLM_API_KEY",
                 "default_base_url": "http://default", "default_model": "default-model"},
        "paid": {"adapter": "openai_compat", "base_url_env": "PAID_LLM_BASE_URL",
                 "model_env": "PAID_LLM_MODEL", "key_env": "PAID_LLM_API_KEY"}},
        "roles": {"market_analyst": {"profile": "free"}},
        "budget": {"max_tokens": 1234, "max_cost_usd": 0.25}}
    providers, budget = build_providers(cfg)
    # the config's selected profile is the default: a caller that skips run_one()
    # must not silently run free, and a per-role override still wins
    assert providers.default_profile == "paid"
    assert providers.for_role("market_analyst").model == "free-model"  # override honored
    assert providers.for_role("market_analyst").base_url == "http://free.local/v1"
    assert providers.for_role("trader").model == "paid-model"          # config default
    assert budget.max_tokens == 1234 and budget.max_cost_usd == 0.25
    await providers.base["free"].close()
    await providers.base["paid"].close()


async def test_load_models_config_reads_repo_yaml():
    cfg = load_models_config()
    assert cfg["profiles"]["free"]["default_base_url"].startswith("http://")
    assert "budget" in cfg and cfg["roles"] == {}
