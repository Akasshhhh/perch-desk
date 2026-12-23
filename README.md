# Perch

[![CI](https://github.com/Akasshhhh/perch-desk/actions/workflows/ci.yml/badge.svg)](https://github.com/Akasshhhh/perch-desk/actions/workflows/ci.yml)

**A risk-gated, multi-agent perpetual futures desk.**

Agents argue. Code decides. An operator approves. The venue reconciles.

Perch is a full-stack trading desk for Hyperliquid perps: three analyst agents debate a
trade, a trader emits a typed order intent, a **deterministic 13-check risk gate** has the
final word, and nothing reaches a venue without an approval ticket or an explicit confirm
card. It runs on a free local model or a paid hosted model by changing a setting, and on
paper, testnet, or a locked mainnet profile through the same code path.

> Status: research / demo system. It is deliberately built around safety and
> auditability, but it is **not** audited for real capital. Mainnet is locked by default
> and was never traded.

---

## Why this exists

LLMs are good at arguing and bad at being trusted with limits. Perch separates the two:

- **Agents propose** a trade from market, derivatives, and news context.
- **A code gate disposes** — no model call, no prompt, no agent output can approve an
  order, raise a limit, switch network, or re-arm the kill switch.
- **A human approves** by default, through a ticket that shows every check on its own line.
- **The venue is reconciled** after every restart; differences are reported, never
  silently overwritten.

The interesting engineering is not the agents. It is the boundary between an agent and
something that signs transactions.

---

## Architecture

```mermaid
flowchart LR
  A["Hyperliquid REST + WS<br/>Cointelegraph RSS"] --> B[("PostgreSQL<br/>point-in-time rows")]
  B --> C["as_of tools<br/>(one choke point)"]
  C --> D["LangGraph<br/>3 analysts → debate → trader → risk debate → PM"]
  D --> E["OrderIntent<br/>typed"]
  E --> F{"Deterministic gate<br/>13 checks, zero LLM"}
  F -->|reject| G["Verdict + append-only audit"]
  F -->|pass| H["Approval ticket<br/>operator"]
  H --> I["Executor<br/>state machine + cloid"]
  I --> J["Paper | Testnet | Mainnet (locked)"]
  J --> K["Fills + positions"]
  K --> B
  K --> L["Reconcile<br/>orders · positions · fills"]
  L --> B
  I --> M["Latency samples<br/>p50 / p95"]
  M --> B
```

Every data read takes an `as_of` timestamp and filters `ts <= as_of` in SQL. Every order
carries its network, client order id, gate verdict, and a persisted state history.

---

## Capabilities

| Area | What it does |
| --- | --- |
| **Point-in-time market data** | Candles, funding, OI, mark, order book, news; 30-day idempotent backfill; live WS with reconnect; gap/stale detection surfaced in the UI |
| **Multi-agent reasoning** | Three parallel analysts, bounded bull/bear debate with a judge, typed `OrderIntent`, three-stance risk debate, PM approve/resize/reject with scored memory |
| **Deterministic risk** | 13 checks from per-network config: allowlist, order/position/exposure caps, leverage, daily loss, price band, data freshness, mandatory stop, stop side, kill state, lock state |
| **Execution** | One venue interface, three targets; persisted state machine; stable `cloid`; venue-resident reduce-only stops; tick/lot/min-notional rounding; submit timeout; restart reconciliation |
| **Web desk** | Next.js App Router + SSE: run stream, desk, approval ticket, history, latency histogram, persistent kill/network/model bar, unmistakable mainnet banner |
| **Copilot** | Streaming chat over 10 closed read tools; writes are single-use confirm cards; poisoned news is fenced and flagged; typed “yes” never confirms |
| **Evaluation** | 25 behavioural cases on a free local model and a paid hosted model, with pass rate, latency, and cost |

---

## Safety invariants

1. **The gate is plain code.** Zero LLM imports under `app/risk/`; no model call decides a limit.
2. **Limits have one source.** `config/risk.<network>.yaml`; `gate()` takes no limits argument.
3. **Approval is the default.** Auto is explicit opt-in; the executor re-gates immediately before submit.
4. **Mainnet is locked.** Only an operator can switch or unlock; the window expires and is audited. An agent or chat path cannot reach it.
5. **One live entry per intent.** A database constraint plus an atomic approval claim make double-submit and restart races lose.
6. **A fill ack is a claim.** It must be corroborated by the venue before a fill or position is written.
7. **Stops rest on the venue**, reduce-only, sized to what actually filled.
8. **Restart reconciles** orders, positions, and fills; it never overwrites.
9. **Keys never leave the server.** Trade-only agent signer; master/agent identity is verified fail-closed; testnet and mainnet keys are never loaded together.
10. **Append-only audit.** A gate verdict and its audit entry commit in the same transaction.
11. **The browser never holds the operator password.** The web tier checks an HMAC session
    cookie and adds the operator header server-side; API and DB are bound to localhost.

---

## Measured results

| Signal | Result |
| --- | --- |
| Backend tests | **302 passed** |
| Frontend tests | **40 passed** |
| Chat evals — free `qwen2.5:7b` | **25/25**, p50 ~15.8 s, **$0** |
| Chat evals — paid `deepseek-v4.1-flash-1017` | **25/25**, p50 ~3.0 s, **$0.0028/run** |
| Live testnet round trip | entry, venue stop, partial close, kill, reconcile, flatten — **flat** |
| Testnet stress matrix | **16 positive runs**, 100% entry fills, 100% stops sized to fill, **zero left behind** |
| Negative checks | ~30 refusal cases (limits, network, keys, kill, cloid replay, future `as_of`) |
| Paid full run | 15 agent stages, intent + gate pass, **~96 s**, **$0.0057** |
| Testnet fees | ~**$0.33** across validation |
| Paid run cost | ~**$0.003–0.006** per run; total LLM spend **under $0.10** |
| Eval cost (paid tier) | **$0.0028** per 25-case suite |
| Order latency (controlled, testnet) | spec p50 **7.8s** / p95 **9.2s**; venue RTT p50 **4.4s** / p95 **4.7s** (20/20 flat) |

Order latency is gate-mark → venue ack; the testnet matrix measured p50 **~4.8 s** including
the approval harness, with sub-second first-send acks. The paid model p50 is the meaningful
model-latency number; free-model latency is machine-dependent.

Testnet evidence (public master account and venue order ids) is in
[Testnet evidence](#testnet-evidence) and [docs/RESULTS.md](docs/RESULTS.md).

---

## Quickstart (under 10 minutes)

### Docker (paper + free model, no venue keys)

```bash
git clone https://github.com/Akasshhhh/perch-desk.git && cd perch-desk
cp .env.example .env
docker compose up --build
make demo-data          # 30d candles/funding + news + data health
```

Paper mode is the default (`NETWORK=paper`) and needs **no venue keys and no paid key**.
Open <http://localhost:3000>, sign in with `change-me` (demo credential; change it), and
start a run. `db` and `api` are published on **127.0.0.1 only**; the web tier proxies every
call server-side.

A free run needs Ollama on the host:

```bash
ollama serve
ollama pull qwen2.5:7b
```

The compose file reaches it at `host.docker.internal:11434` (with a Linux `host-gateway`
mapping). Override `FREE_LLM_BASE_URL_IN_DOCKER` if Ollama lives elsewhere. Without a model,
a run fails honestly on the run page; the rest of the desk still works.

### Without Docker

```bash
docker compose up -d db

cd backend
python3 -m venv .venv && source .venv/bin/activate
pip install -e '.[dev]'
python -m app.backfill --days 30 --symbols BTC,ETH,SOL
python -m app.news && python -m app.datahealth
uvicorn app.api:app --port 8000

# second terminal
cd frontend && npm install
API_BASE_URL=http://localhost:8000 OPERATOR_PASSWORD=change-me APP_SECRET=change-me npm run dev
```

### Switching model and network

| Setting | How |
| --- | --- |
| Model profile | Runs page (`free` / `paid`), or `MODEL_PROFILE`; per-role overrides in `config/models.yaml` |
| Network | Desk → Operator controls (`paper` / `testnet` / `mainnet`); mainnet needs an unlock window |
| Kill switch | Persistent bar on every page, or `make kill`; reason required and audited |
| Approve execution | Approving a ticket executes inline by default (`AUTO_EXECUTE_ON_APPROVE=true`, still re-gated/claimed/lock-checked); set `false` to only mark approved, then run `python -m app.exec.runner --intent-id <id>` |

**Before a testnet run**, snapshot the testnet network's own public mark prices — the
gate's price band, stop side and freshness for a testnet order read the testnet mark, not
the mainnet one:

```bash
make testnet-data      # python -m app.market.network_marks --network testnet
```

`run_one` also snapshots at run start, so a run never rejects merely because the CLI was
not run; `make testnet-data` exists for manual/UI refresh (and the demo). Paper keeps
reading live mainnet marks — it fills against them.

A read-only mainnet account proof needs no key:

```bash
cd backend && python -m app.exec.account --network mainnet --address <public-address>
```

Venue credentials are separate and never loaded together:

```
HL_TESTNET_ACCOUNT_ADDRESS   # master account
HL_TESTNET_API_WALLET_KEY    # agent signer
HL_MAINNET_ACCOUNT_ADDRESS
HL_MAINNET_API_WALLET_KEY    # mainnet stays locked
```

The venue builder fails closed if the configured account is an agent rather than its
master, or if the signer belongs to a different master.

---

## Tests and evaluation

```bash
make test                 # backend pytest + web Jest
make eval                 # 25 cases × free + paid, against an isolated DB
make reconcile            # restart reconciliation report
```

`make eval` skips cleanly when a provider is unreachable and never counts a skip as a pass.
It asserts behaviour — tools called, sources cited, cards opened, refusals, injection flags —
and fingerprints database writes before and after every turn. See [docs/RESULTS.md](docs/RESULTS.md).

The backend suite skips database tests cleanly without Postgres; CI runs them against a
service container.

---

## The desk

| Route | What you get |
| --- | --- |
| `/runs` | Start a run; list history |
| `/runs/[id]` | Live agent stream, debate, intent, every gate check, approval ticket |
| `/desk` | Equity, positions, open orders, fills, stale-data banner, operator controls |
| `/history` | Runs, decisions, orders, audit trail, cost per run, latency histogram |
| Copilot | Read the desk, then confirm writes through a card — never through text |

Quality bar: loading/empty/error/disconnected/stale states, tabular numerals, non-colour
side/PnL cues, keyboard focus, laptop width, UTC timestamps.

---

## Project layout

```
backend/app/           FastAPI, LangGraph agents, deterministic gate, execution, chat
backend/tests/         pytest: contracts, gate, execution, pipeline, chat, API, evals
frontend/app/          Next.js App Router pages + server route handlers (proxy, SSE)
frontend/components/   desk UI: stream, ticket, kill switch, histogram, chat, data health
config/                risk.<network>.yaml, models.yaml
docs/                  CONTRACTS.md, TOUR.md, RESULTS.md, test report
evals/                 25-case behavioural eval suite
DECISIONS.md           architecture, trade-offs, chop-score definition, live bug log
STATE.md               live project state, evidence, known gaps
```

---

## Design notes

- **Point-in-time is a signature, not a convention.** Every tool requires `as_of`; the filter
  lives in SQL. The in-progress candle bucket is excluded so a historical run cannot see a
  close that happened later.
- **Idempotency is a schema property.** Unique keys plus `ON CONFLICT`; `cloid` is stable per
  intent, attempts rotate only after a terminal venue state.
- **The gate is re-run at execution.** The pass that counts is the one immediately before
  submit, not the one from the approval.
- **Acknowledgements are verified.** A fill ack is corroborated against `/info` before any
  position is written; a contradiction defers and audits instead of inventing a fill.
- **Reconciliation is a report.** Three ledgers (orders, positions, fills); adoption is a
  separate audited operator action.

More: [DECISIONS.md](DECISIONS.md) includes the architecture, the chop-score definition, the
mainnet-unlock checklist, and a 13-row **live integration log** of real venue bugs found and
fixed during testing.

---

## Testnet evidence

Public **master** account (the agent signer trades on its behalf; no mainnet access):

`0xf5FD0711ABc0E3e5907Cd2B20D0F3974aac877A9`

A completed round trip (verifiable via the Hyperliquid testnet API,
`{"type":"userFills","user":<address>}`):

| Step | Venue ids | Detail |
| --- | --- | --- |
| Entry | oid `67017050220`, tid `315638913829913` | BTC 0.00103 @ 48155 |
| Protective stop | oid `67018716088` | Stop Market trigger 47235, reduce-only |
| Partial close | oid `67019032962`, tid `819982621191582` | 0.00051 @ 48207 |
| Kill switch | — | stop cancelled, open orders 0 |
| Flatten | — | remainder + dust closed; account flat |
| Reconciliation | row 5 | orders and positions, no diffs |

**Latest target-mark dry run (2026-12-13):** paid BTC run on testnet, entry
`0.00742 @ 48000` (oid `67083426604`, tid `263781720158771`), reduce-only stop
`47300` (oid `67084317072`), 50% cut `0.00371` (oid `67084383301`), kill cancelled
the stop, remainder closed reduce-only (oids `67085328188`, `67085347313`) after a
local DNS outage forced a manual recovery; account flat at 400.53. This run is what
proved the gate now prices on the **testnet** mark and the stop rests below the fill.

No mainnet order was placed. Full log and corrections: [docs/TEST-REPORT-2026-12-12.md](docs/TEST-REPORT-2026-12-12.md).

**Demo-recording take (2026-12-16, in the video):** paid BTC run on testnet, market
sell `$350` notional with a `43430` stop. Approve auto-executed on the venue: entry
filled `0.00816 BTC @ 42720.376` (oid `67274829101`; venue tids `14450775031283`,
`1046472189451083`, `489129785331809`, `839270491603105`, `26194830866436`,
`1017080485645757`), protective reduce-only stop oid `67274830956`; kill switch
cancelled the stop; chat confirm cards drove the 50% cut (close oid `67274903636`,
tid `208862233486657`, `0.00408 @ 42843`) and close-all (oid `67274922183`, tids
`113136089946769`, `458412911414802`, `2521480857330`, `0.00408 @ 42839.588`);
testnet account ended flat at `398.052596 USDC`, positions `[]`, open orders `0`.
The video's reconcile overlay is real: it lists six venue-only fills from earlier
discarded takes (the demo DB was reset between takes) rather than hiding them; this
take's orders, positions and fills matched the venue.

---

## Deliverables checklist

| Assignment deliverable | Status |
| --- | --- |
| Repo started empty, real commit history | ✅ 180+ commits, conventional prefixes, no squashes |
| `README.md` setup <10 min, `.env.example`, model/network switching, paper/tests/evals | ✅ this file |
| `DECISIONS.md` (architecture, departures, trade-offs, chop score, cuts, mainnet checklist) | ✅ [DECISIONS.md](DECISIONS.md) |
| Demo video 5–8 min | ✅ [docs/demo.mp4](docs/demo.mp4) — 5:25, neural narration + clean burned-in sentence captions |
| Results: eval pass rate, run latency, cost/run, order p50/p95, total spend | ✅ [docs/RESULTS.md](docs/RESULTS.md) |
| Testnet evidence: public address + order ids | ✅ public master address + take ids above |
| Stretch goals | none — deliberately zero until the six core areas were done |

## Status and roadmap

**Shipped:** all six capability areas above; auto-execute on operator approve
(`AUTO_EXECUTE_ON_APPROVE`, still re-gated/claimed/lock-checked); live testnet round trips
and the recorded testnet fill / venue stop / kill / chat cut / close-all; target-network
marks and fill-side stop re-anchoring; **302 backend + 40 frontend tests**; 25-case
free/paid evals; Docker Compose; structured logs; alert notifier; chat confirm cards;
mainnet lock.

**Known limits, stated on purpose:**

- Mainnet locks and refuses correctly; a mainnet **account read** is proven read-only via
  `python -m app.exec.account` (no key, no signer), but no mainnet key is configured.
- Chat answers cite sources as a footer; **per-number** source links are the next step.
- One shared operator credential; viewer/trader/admin roles are documented, not built.
- Dependencies and Docker base images are not digest-pinned.
- The kill switch flatten path is operator-CLI; UI/chat engage cancels orders but does not
  flatten.
- Free-model runs are slow on a laptop; the paid profile is the demo profile.

**Next:**

1. A live alert channel; lockfile/digest pinning.
2. Per-number citations and a stricter grounding eval.
3. Roles/RBAC; deployment + tracing.
4. Stretch: second venue behind the interface, replay harness, MCP server.

---

## Built with AI

This project was built with an agent team (architect, backend, UI/QA) working against a
shared `STATE.md` and frozen `docs/CONTRACTS.md`, with model routing driven by cost and task
type. The useful part is not that agents wrote code; it is that **every agent claim was
verified by a test, a live venue query, or an independent review**. Where the AI was wrong
is documented, not hidden: a “nested orderStatus” parser that read a real fill as
unverified, a cost table that billed a $0.002 run as $19, and a venue-identity bug that
looked like a broken exchange. All three are in the test report and the live integration
log, each with the regression test that now guards it.

---

## Disclaimer

Research software. Testnet and paper only. No warranty; do not point this at real funds
without an independent security review, key management, and the roadmap above.

---

## Demo video

**[Play the 5:25 demo → docs/demo.mp4](docs/demo.mp4)**

Recorded on **2026-12-16** from the real app on testnet (1280×720, Playwright Chromium
capture). Narration and captions were re-recorded on **2026-12-23**: a tighter 40-cue
script timed to the capture, the `en-US-BrianNeural` neural voice (Edge TTS; the local
OpenRouter key expired, so the documented fallback was used), loudness-normalized audio
(−16 LUFS), and clean full-sentence lower-third captions. No mainnet order was placed; the
browser only drives the app, which signs server-side with the agent key.

| Time | Beat |
| --- | --- |
| 0:00 | Title: agents argue, code decides — 13-check deterministic gate, approval, venue, reconcile |
| 0:22 | Operator login + persistent bar: testnet, paid profile, kill switch armed, mainnet locked |
| 0:45 | Edit a passed ETH ticket to `999999`: gate re-runs, `order_notional`/caps FAIL, no new ticket |
| 1:10 | Approve a paid BTC run: auto-execute **fills** on testnet + places the venue-resident reduce-only stop |
| 1:38 | Desk: short position, resting stop, venue fill id, fresh 15-channel data health |
| 1:56 | Kill switch engages → venue cancel pass cancels the stop; re-arm |
| 2:18 | Copilot read with tool/source chips; cut confirm card; typed “yes” does nothing; Confirm opens a pending ticket |
| 2:53 | Approve cut ticket → real testnet 50% reduce-only fill; Confirm close-all → remainder filled; account flat |
| 3:36 | `docker compose restart api` + three-ledger reconcile overlay (orders, positions, fills) |
| 4:04 | History + measured results: 25/25 evals free and paid; controlled latency p50 7.8 s / p95 9.2 s |
| 4:35 | Mainnet lock holds: switching to mainnet refused with no operator unlock window |
| 5:00 | Close: research software, testnet/paper only, bugs logged with regression tests |

The take used `NETWORK=testnet`, `MODEL_PROFILE=paid`, `AUTO_EXECUTE_ON_APPROVE=true`;
the recording script lives outside the repo (local scratch only).
