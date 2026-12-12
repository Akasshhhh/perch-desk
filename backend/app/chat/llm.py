"""Chat LLM: the same config-driven provider set the pipeline uses.

`config/models.yaml` profiles (free/paid) + env keys are the only source. Chat adds
no second adapter and no second credential path; the default is the active profile,
`paid` is opt-in per request.
"""
from app.agents.providers import LLMProvider, build_providers, load_models_config


def build_chat_llm(profile: str = "free") -> tuple[LLMProvider, str]:
    """Return (provider, resolved_profile). Unknown profile falls back to free."""
    providers, _ = build_providers(load_models_config())
    resolved = profile if profile in providers.base else "free"
    return providers.base[resolved], resolved


__all__ = ["build_chat_llm"]
