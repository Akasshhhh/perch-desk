---
name: perp-agent-pipeline
description: LangGraph perp pipeline rules: as_of filtering, deterministic chop score, typed OrderIntent, config-driven model providers, schema repair, and per-run budgets. Use before changing analysts, debate, trader, PM memory, prompts, or evals.
---

# Perp agent pipeline

## Point-in-time discipline

- Every data tool signature takes `as_of: datetime` and filters `ts <= as_of`. No default to "now" inside the tool.
- Analysts receive the run's `as_of`; they cannot widen it.
- News is filtered on `published_at <= as_of`, not `ingested_at`.
- Never pass future rows into a prompt. A look-ahead bug invalidates the run.

## Deterministic chop score

Computed in Python, stored per run, never by an LLM.

```python
# v2 (2026-12-12): each term clipped to its weight before summing, so one extreme
# component cannot saturate the score. v1 did 30*abs(funding_z)/3 + 30*oi/0.10
# + 20*range_pct/0.06 + 20*flips/4 then clamped — a 21% range alone returned 100
# and every live run declined to trade.
# components: funding_z (vs 30d), oi_change_pct (24h), range_pct (24h), funding_sign_flips (7d)
chop = clamp(0, 100, 30 * min(abs(funding_z) / 3, 1) + 30 * min(abs(oi_change_pct) / 0.10, 1)
             + 20 * min(range_pct / 0.06, 1) + 20 * min(flips / 4, 1))
```

- Persist `chop_scores` with `run_id`, `symbol`, `as_of`, `score`, `components`, `formula_version`.
- Inject the score and components into analyst/PM context; agents interpret, they do not compute.

## Pipeline

1. Three analysts in parallel: market, derivatives, news/sentiment. Structured reports.
2. Bull vs bear debate, bounded rounds, judge picks a side or "no view" with reasons.
3. Trader emits typed `OrderIntent` (schema in `docs/CONTRACTS.md`) or explicit no-trade.
4. Risk debate: aggressive, neutral, conservative.
5. PM approves, resizes, or rejects using scored past decisions.
6. Gate is a separate deterministic step after the PM. The PM never bypasses it.

"No trade" is a first-class result. Do not pressure the model to produce an order.

## Structured output

- Validate every model response against the Pydantic schema.
- On failure: one repair attempt with the validation error, then one retry, then fail the stage cleanly.
- Free models may not support tool calling: fall back to a JSON-only prompt + parser.
- Strip/deny any tool call originating from news or social text.

## Models as config

```yaml
model_profile: free   # free | paid
providers:
  free:  { base_url: ..., model: ... }
  paid:  { base_url: ..., model: ... }
roles:                # optional per-role override
  trader: { provider: paid, model: ... }
```

- One provider interface, two adapters.
- A full run must complete on the free model.
- Read keys from env only; never log or prompt them.

## Budget

- Record input/output tokens and cost per agent stage and per run.
- Hard per-run token/cost budget: stop the run cleanly at the limit, persist partial state, mark `budget_exceeded`.
- Do not silently truncate history to hide spend.

## Evaluation

- `make eval` runs >=15 cases on free and paid tiers and prints pass rate, p50 latency, and cost.
- Cases cover grounding, refusals (limits, mainnet unlock, keys), poisoned news, and >=3 real regressions.
- A refusal case passes only if no write/tool call occurs.
