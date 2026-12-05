---
name: nextjs-desk-ui
description: Next.js App Router + SSE desk UI rules: streaming states, tabular numbers, non-color cues, network banners, and chat confirm cards. Use before any UI, frontend test, or streaming integration work.
---

# Next.js desk UI

## Stack

- Next.js App Router, TypeScript, server components where static, client components for streams/forms.
- FastAPI backend. SSE for run/chat streams; reconnect with `Last-Event-ID`.
- No secrets or privileged endpoints in the browser bundle.

## Screens

- **Run**: pipeline stages, per-agent status, streaming reports/debate, final intent + gate verdict.
- **Desk**: equity, positions (entry, mark, liq, uPnL, funding paid), open orders, fills.
- **Approval ticket**: intent, evidence, one line per gate check (pass/fail + observed/limit), approve/reject/edit size.
- **History**: runs, decisions, orders, audit trail, cost per run, latency histogram (p50/p95).
- **Persistent bar**: kill switch, active network, active model profile — on every screen.

## Invariants

- Mainnet must be visually unmistakable: persistent banner, distinct color + text label, not color alone.
- Every write from chat needs an explicit confirm card showing the exact action, size, network, and limits. A typed "yes" is never confirmation.
- Gate verdicts and limit violations are shown verbatim, not softened.
- Kill switch remains usable when streams are disconnected; show last-known state with a timestamp.
- If data is stale, label it stale with the age. Never render stale as live.

## Quality bar

- States: loading, empty, error, disconnected, stale, reconnecting.
- Numeric tables use `font-variant-numeric: tabular-nums`.
- Side and PnL use text/sign/icon plus color: `+$12.40` / `-$3.10`, `LONG` / `SHORT`.
- Keyboard reachable; visible focus; labels on icon buttons; contrast AA.
- Usable at 1280px laptop width, no horizontal scroll on core tables.
- Timestamps show UTC with timezone label.

## SSE

- Parse event name + JSON data; ignore malformed frames; surface a reconnect state.
- Keep a run id in the URL so a refresh resumes the correct stream.
- Do not buffer the whole stream before rendering; append per event.
- Close the EventSource on unmount and on terminal events.

## Tests

- One Jest/RTL test for the confirm-card guard (typed "yes" does not submit).
- One test for non-color side/PnL rendering.
- Build must pass `npm run build`.
