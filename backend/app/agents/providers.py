"""One LLMProvider interface, two adapters, config-driven per role.

complete(role, schema, system, context) -> (validated_model, usage). Every adapter
runs the same repair loop: validate -> on failure one repair attempt with the
validation error -> one fresh retry -> StageError (the stage then fails cleanly).

Keys come from env only (FREE_LLM_* / PAID_LLM_*); they are never logged, never
placed in prompts. Cost per call is usage x the profile's per-1k rates.
"""
import asyncio
import json
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

import httpx
import yaml
from pydantic import BaseModel, ValidationError


class StageError(Exception):
    """A stage failed after the repair loop; the run ends cleanly with this."""


class BudgetExceeded(Exception):
    pass


@dataclass
class Usage:
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0


@dataclass
class Budget:
    max_tokens: int = 400_000
    max_cost_usd: float = 0.50
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    stages: int = 0

    def add(self, usage: Usage) -> None:
        self.tokens_in += usage.tokens_in
        self.tokens_out += usage.tokens_out
        self.cost_usd += usage.cost_usd
        self.stages += 1

    def check(self) -> None:
        if self.tokens_in + self.tokens_out > self.max_tokens or self.cost_usd > self.max_cost_usd:
            raise BudgetExceeded(
                f"tokens={self.tokens_in + self.tokens_out}/{self.max_tokens} "
                f"cost=${self.cost_usd:.4f}/${self.max_cost_usd}")


class LLMProvider(Protocol):
    model: str

    async def complete(self, role: str, schema: type[BaseModel],
                       system: str, context: str) -> tuple[BaseModel, Usage]: ...


RawCall = Callable[[str | None], Awaitable[tuple[str, Usage]]]


def parse_json_payload(text: str) -> dict:
    """Extract the JSON object from a model reply: strip code fences, first { to last }."""
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`").lstrip("json").strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("no JSON object in reply")
    payload = json.loads(text[start:end + 1])
    if not isinstance(payload, dict):
        raise ValueError("reply is not a JSON object")
    return payload


async def repair_loop(call: RawCall, schema: type[BaseModel]) -> tuple[BaseModel, Usage]:
    """call(repair=None) -> (raw_text, usage). Attempt -> repair with the error ->
    one fresh retry -> StageError. Usage accumulates across every attempt."""
    text, usage = await call(None)
    try:
        return schema.model_validate(parse_json_payload(text)), usage
    except (ValueError, ValidationError) as err:
        first_err = str(err)[:1200]
    text2, usage2 = await call(
        f"Your previous reply was invalid: {first_err}. "
        "Reply with ONLY a corrected JSON object matching the schema, "
        "including every required field.")
    usage = Usage(usage.tokens_in + usage2.tokens_in, usage.tokens_out + usage2.tokens_out,
                  usage.cost_usd + usage2.cost_usd)
    try:
        return schema.model_validate(parse_json_payload(text2)), usage
    except (ValueError, ValidationError) as err:
        second_err = str(err)[:1200]
    text3, usage3 = await call(
        f"Still invalid: {second_err}. Emit a complete JSON object with all "
        "required fields populated, and no schema text.")
    usage = Usage(usage.tokens_in + usage3.tokens_in, usage.tokens_out + usage3.tokens_out,
                  usage.cost_usd + usage3.cost_usd)
    try:
        return schema.model_validate(parse_json_payload(text3)), usage
    except (ValueError, ValidationError) as err:
        raise StageError(f"{schema.__name__}: invalid output after repair+retry: {err}") from err


class OpenAICompatProvider:
    """Any OpenAI-compatible endpoint: Ollama (free), Groq, paid relays."""

    def __init__(self, base_url: str, model: str, api_key: str | None = None,
                 cost_per_1k_in: float = 0.0, cost_per_1k_out: float = 0.0,
                 timeout_s: float | None = None, json_schema: bool = False,
                 max_concurrency: int = 4, max_tokens: int = 800):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.json_schema = json_schema
        self.cost_in, self.cost_out = cost_per_1k_in, cost_per_1k_out
        # A local 7B behind Ollama thrashes when the three analysts fan out at
        # once; config/models.yaml sets free=1, paid=4. A slow queue can also
        # exceed 300s, so default 600s (override LLM_TIMEOUT_S).
        timeout_s = timeout_s or float(os.environ.get("LLM_TIMEOUT_S", "600"))
        self.max_tokens = max_tokens
        self._sem = asyncio.Semaphore(max(1, max_concurrency))
        self._client = httpx.AsyncClient(timeout=timeout_s)

    async def close(self) -> None:
        await self._client.aclose()

    async def _call(self, system: str, context: str, repair: str | None,
                    schema: type[BaseModel] | None = None) -> tuple[str, Usage]:
        messages = [{"role": "system", "content": system},
                    {"role": "user", "content": context}]
        if repair:
            messages.append({"role": "assistant", "content": "(invalid JSON reply)"})
            messages.append({"role": "user", "content": repair})
        # Strict JSON Schema when the route supports it (OpenRouter/DeepSeek);
        # json_object is the fallback for local Ollama. Prevents the model from
        # echoing the schema instead of an instance.
        if self.json_schema and schema is not None:
            fmt = {"type": "json_schema",
                   "json_schema": {"name": schema.__name__,
                                   "schema": schema.model_json_schema(), "strict": True}}
        else:
            fmt = {"type": "json_object"}
        body = {"model": self.model, "messages": messages, "temperature": 0,
                "max_tokens": self.max_tokens, "response_format": fmt}
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        async with self._sem:
            r = await self._client.post(f"{self.base_url}/chat/completions",
                                        json=body, headers=headers)
            r.raise_for_status()
        data = r.json()
        u = data.get("usage") or {}
        t_in, t_out = u.get("prompt_tokens", 0), u.get("completion_tokens", 0)
        choices = data.get("choices") or []
        msg = (choices[0].get("message") if choices else None) or {}
        # A reasoning model can return content=null (or no choices) when it spends
        # the budget on reasoning; the repair loop handles "" as invalid, but a
        # raw None used to crash on .strip().
        text = msg.get("content") or ""
        return (text,
                Usage(t_in, t_out, t_in / 1000 * self.cost_in + t_out / 1000 * self.cost_out))

    async def complete(self, role: str, schema: type[BaseModel],
                       system: str, context: str) -> tuple[BaseModel, Usage]:
        return await repair_loop(
            lambda repair: self._call(system, context, repair, schema), schema)


class FakeProvider:
    """Deterministic offline provider. Emits valid per-role payloads derived from the
    context JSON (latest_close comes from stored rows, so every number traces to data).

    weak_json_first: the first call per role returns malformed JSON to exercise the
    repair loop. weak_json_always: never recovers -> the stage fails cleanly.
    """

    def __init__(self, model: str = "fake-free", *, no_trade: bool = False,
                 judge_no_view: bool = False, weak_json_first: bool = False,
                 weak_json_always: bool = False, tokens_out: int = 80):
        self.model = model
        self.no_trade = no_trade
        self.judge_no_view = judge_no_view
        self.weak_json_first = weak_json_first
        self.weak_json_always = weak_json_always
        self.tokens_out = tokens_out
        self._called: set[str] = set()

    def _usage(self, context: str) -> Usage:
        return Usage(tokens_in=100 + len(context) // 4, tokens_out=self.tokens_out)

    def _payload(self, role: str, context: str) -> dict:
        close = _context_number(context, "latest_close")
        if role in ("market_analyst", "derivs_analyst", "news_analyst"):
            return {"role": role, "summary": f"offline {role} read of stored rows at as_of",
                    "signals": ["price above 24h open", "funding contained"],
                    "bias": "bullish" if role != "news_analyst" else "neutral", "confidence": 60}
        if role in ("bull", "bear"):
            return {"side": role, "argument": f"offline {role} case from the analyst reports",
                    "key_evidence": ["trend intact", "funding not extreme"]}
        if role == "judge":
            if self.judge_no_view:
                return {"side": "no_view", "reasons": ["evidence split", "chop elevated"]}
            return {"side": "bull", "reasons": ["trend and momentum agree"]}
        if role == "trader":
            if self.no_trade or close is None:
                return {"action": "no_trade", "reason": "chop score high; stand aside"}
            return {"action": "order", "reason": "bull verdict with contained funding",
                    "side": "buy", "notional_usd": "500", "order_type": "market",
                    "limit_price": None, "leverage": "2",
                    "stop_loss": str(round(close * 0.98, 2)),
                    "take_profit": str(round(close * 1.06, 2)),
                    "reduce_only": False, "time_in_force": "Gtc",
                    "thesis": "offline bull thesis from stored market rows",
                    "invalidation": "close below stop loss invalidates the thesis"}
        if role in ("risk_aggressive", "risk_neutral", "risk_conservative"):
            stance = role.removeprefix("risk_")
            return {"stance": stance,
                    "verdict": "support" if stance != "conservative" else "resize",
                    "suggested_notional_usd": "400" if stance == "conservative" else None,
                    "reasons": [f"offline {stance} sizing view"]}
        if role == "pm":
            if self.judge_no_view:
                return {"action": "reject", "final_notional_usd": None,
                        "reasons": ["judge expressed no view"]}
            return {"action": "approve", "final_notional_usd": "500",
                    "reasons": ["risk debate supports the size", "memory neutral"]}
        raise ValueError(f"unknown role {role}")

    async def _raw_call(self, role: str, context: str, repair: str | None) -> tuple[str, Usage]:
        weak = self.weak_json_always or (self.weak_json_first and role not in self._called)
        self._called.add(role)
        text = "{not valid json !!!" if weak else json.dumps(self._payload(role, context))
        return text, self._usage(context)

    async def complete(self, role: str, schema: type[BaseModel],
                       system: str, context: str) -> tuple[BaseModel, Usage]:
        return await repair_loop(lambda repair: self._raw_call(role, context, repair), schema)


def _context_number(context: str, key: str) -> float | None:
    try:
        return float(json.loads(context).get(key))
    except (ValueError, TypeError, json.JSONDecodeError):
        return None


@dataclass
class ProviderSet:
    """Providers by profile name + optional per-role overrides (role -> profile).

    `default_profile` is the run's selected profile (free|paid); per-role overrides
    in config/models.yaml still win. Without it, --profile paid silently ran free.
    """
    base: dict[str, LLMProvider]
    overrides: dict[str, str] = field(default_factory=dict)
    default_profile: str = "free"

    def for_role(self, role: str) -> LLMProvider:
        profile = self.overrides.get(role) or self.default_profile
        return self.base.get(profile) or self.base["free"]


def load_models_config(path: str | Path | None = None) -> dict:
    p = Path(path) if path else Path(__file__).resolve().parents[3] / "config" / "models.yaml"
    return yaml.safe_load(p.read_text()) or {}


def build_providers(cfg: dict) -> tuple[ProviderSet, Budget]:
    """config/models.yaml + env -> ProviderSet + Budget. Keys are read from env
    (FREE_LLM_* / PAID_LLM_*), never stored, never logged."""
    providers: dict[str, LLMProvider] = {}
    for name, prof in cfg.get("profiles", {}).items():
        if prof.get("adapter") == "fake":
            providers[name] = FakeProvider(model=prof.get("model", f"fake-{name}"))
            continue
        providers[name] = OpenAICompatProvider(
            base_url=os.environ.get(prof.get("base_url_env", ""),
                                    prof.get("default_base_url", "")),
            model=os.environ.get(prof.get("model_env", ""), prof.get("default_model", "")),
            api_key=os.environ.get(prof.get("key_env", "")) or None,
            cost_per_1k_in=float(prof.get("cost_per_1k_in", 0)),
            cost_per_1k_out=float(prof.get("cost_per_1k_out", 0)),
            json_schema=bool(prof.get("json_schema", False)),
            max_concurrency=int(prof.get("max_concurrency", 4)),
            max_tokens=int(prof.get("max_tokens", 800)))
    overrides = {role: spec["profile"]
                 for role, spec in cfg.get("roles", {}).items() if "profile" in spec}
    budget_cfg = cfg.get("budget", {})
    # The profile the config selects is the run's default, not a hardcoded "free":
    # a caller that skips run_one() (which also sets it) must not silently run free.
    default = str(cfg.get("model_profile", "free"))
    return (ProviderSet(providers, overrides, default_profile=default),
            Budget(max_tokens=int(budget_cfg.get("max_tokens", 400_000)),
                    max_cost_usd=float(budget_cfg.get("max_cost_usd", 0.50))))
