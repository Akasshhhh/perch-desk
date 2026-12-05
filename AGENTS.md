# AGENTS.md — Project rules

48-hour sprint: **Multi-Agent Perp DEX Trading Desk**.
Python/FastAPI + LangGraph + Hyperliquid + PostgreSQL + Next.js/TypeScript + Docker Compose.

## Start every task here

1. Read `STATE.md` (current focus, done, next command).
2. Read `docs/CONTRACTS.md` (tables, schemas, endpoints). Do not invent shapes.
3. Pick the cheapest capable subagent via the `subagent-routing` skill.
4. Before finishing: update `STATE.md` with evidence and the exact next step.

## Non-negotiable invariants

1. **Risk gate and kill switch are plain code, zero LLM.** No agent, prompt, or chat message can bypass, raise a limit, or approve its own order.
2. **Mainnet starts locked.** Only an operator (UI admin action / CLI) can switch network or unlock. No agent, chat, or tool path can.
3. **Separate config per network.** Limits, keys, endpoints, and records for paper/testnet/mainnet never mix. Testnet and mainnet keys are never loaded together.
4. **Point in time.** Every data/agent tool filters by `as_of`; no row with `ts > as_of` ever reaches a prompt or an intent.
5. **Keys never leave the server.** No keys in the repo, logs, traces, browser payloads, prompts, or test fixtures. Trade-only/agent wallet only.
6. **Every order passes the gate and is persisted** with network, client order id (`cloid`), and state-machine history. Retries are idempotent.
7. **Stops rest on the venue** as reduce-only trigger orders.
8. **Restart reconciles and reports diffs**, never silently overwrites local state.
9. **Approval mode is the default.** Auto is explicit opt-in.
10. **No secrets, no real funds, no mainnet order.**

## Model routing (OpenCode Go)

| Tier | Model |
| --- | --- |
| Architect / plan | `opencode-go/kimi-k3.1-pro` |
| Workhorse / build | `opencode-go/glm-5.3` |
| Fast / UI / tests | `opencode-go/deepseek-v4.1-flash` |
| Micro / search | `opencode-go/mimo-v2.6-flash` |
| Fallback (outage only) | `opencode-go/iceman-contributor-free` |

Never route to `$15`-pool models: `grok-4.7`, `qwen3.8-max`, `claude-haiku-5-5`, `deepseek-v4-pro`.

## Git policy

1. **Granular atomic commits.** Every slice lands as **3–6 logical commits as you build**, never one giant commit per slice. Example history for a data slice: `feat(data): add postgres schema and migrations` → `feat(data): add hyperliquid ws + rest client` → `feat(data): add idempotent 30d backfill` → `test(data): verify as_of filtering and backfill idempotency`. Never squash. Never amend pushed history.
2. **Conventional prefixes.** `feat(scope):`, `fix(scope):`, `test(scope):`, `refactor(scope):`, `docs:`, `chore:`. Scopes: `data`, `agents`, `risk`, `exec`, `api`, `ui`, `copilot`, `evals`, `infra`.
3. **Commit real fixes.** When a test or integration check fails and you fix it, land the fix as its own `fix(scope): ...` commit. Never amend or squash it away. These real bugs feed the C6 regression evals and the README.
4. **Never commit secrets or untracked artifacts.** Before every commit, verify `git diff --cached` contains no `.env` files, keys, large dumps, `node_modules`, or venvs. Run `git status` first; no `git add -A` on a dirty tree with unrelated work.

## Context handoff protocol

- `/handoff` rewrites `STATE.md` with: done + evidence, current focus, exact next command, blockers, decisions, files touched.
- A fresh session must be able to continue from `STATE.md` + `docs/CONTRACTS.md` alone.
- If a session is getting long or the model is drifting, hand off instead of pushing on.
- Contract changes go in `docs/CONTRACTS.md` in the same change as the code that uses them.

## Slash commands

- `/slice C1` — implement one requirement slice, test, update STATE, atomic commit.
- `/handoff` — write zero-loss handoff into STATE.md.
- `/review` — read-only architect audit of recent changes.

## Definition of done (per slice)

- Code implements the contract; no look-ahead, no secret leakage.
- One runnable check fails if the logic breaks.
- Targeted tests pass; exact command recorded in `STATE.md`.
- `STATE.md` updated; one atomic commit made.
