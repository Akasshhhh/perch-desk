---
name: subagent-routing
description: Route work to the cheapest capable subagent and keep token usage low. Use whenever delegating a task, choosing an agent/model, or starting a new slice.
---

# Subagent routing

## Model tiers (this repo)

| Tier | Model ID | Use |
| --- | --- | --- |
| Architect | `opencode-go/kimi-k3.1-pro` | Design, contracts, hard bugs, reviews |
| Workhorse | `opencode-go/glm-5.3` | Backend, agents, heavy implementation |
| Fast/UI | `opencode-go/deepseek-v4.1-flash` | Next.js, tests, boilerplate, docs |
| Micro | `opencode-go/mimo-v2.6-flash` | Search, logs, tiny edits, STATE.md |
| Fallback | `opencode-go/iceman-contributor-free` | Provider outage / rate limit only |

Never route to a `$15`-pool model: `opencode-go/grok-4.7`, `opencode-go/qwen3.8-max`, `opencode-go/claude-haiku-5-5`, `opencode-go/deepseek-v4-pro`.

## Routing table

| Task | Agent |
| --- | --- |
| System design, `docs/CONTRACTS.md`, `DECISIONS.md`, async/WS/state-machine root cause, review | `architect` |
| C1 market data/backfill, C3 gate/kill switch, C4 execution | `backend-core` |
| C2 LangGraph pipeline, C6 chat copilot, `make eval` | `ai-agents` |
| C5 Next.js UI, Jest/pytest, docker-compose, CI, README | `frontend-qa` |
| Search, log parsing, one-file config edit, STATE.md update | `quick-worker` |

Split cross-cutting work by requirement, not by file. One subagent owns one slice at a time.

## Token-saving rules

1. Pass paths and section names, not file contents. Say "read `docs/CONTRACTS.md` section Orders", not a 300-line paste.
2. Every subagent reads `STATE.md` and `docs/CONTRACTS.md` first; they are auto-loaded, so do not repeat them.
3. Require a fixed return shape: files changed, tests run + result, open risks, next step. No transcripts.
4. Ask for file:line references instead of pasted code.
5. Do not re-read files the subagent already summarized. Do not send the same context twice.
6. Escalate only on failure or ambiguity: workhorse -> architect. Never start at architect.
7. Use `quick-worker` for anything under ~2 minutes of search/edits.
8. If a run is going long, stop and write a `/handoff` instead of dragging context forward.
