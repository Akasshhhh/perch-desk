# frontend/ — Next.js App Router desk UI

Thin, complete desk for the FastAPI backend. The browser never calls FastAPI
directly: server components read through the server, and every write goes through
an allow-listed route handler that adds `x-operator-password` server-side.

```bash
npm install
API_BASE_URL=http://localhost:8000 \
OPERATOR_PASSWORD=change-me \
APP_SECRET=change-me \
npm run dev          # http://localhost:3000 → /login
```

| Script | What |
| --- | --- |
| `npm run dev` | dev server on :3000 |
| `npm run build` / `npm start` | production build / serve (standalone) |
| `npm test` | Jest + React Testing Library |
| `npm run lint` | `tsc --noEmit` |

## Files

| Path | Purpose |
| --- | --- |
| `app/layout.tsx` | persistent bar (network, model, kill switch) + nav on every page |
| `app/login` | operator sign-in → httpOnly HMAC cookie |
| `app/runs`, `app/runs/[id]` | run list + SSE stream, agents, intent, ticket |
| `app/desk` | equity, positions, open orders, fills, operator controls |
| `app/history` | runs, decisions, orders, audit, cost, latency histogram |
| `app/api/session` | verify password against the backend, set/clear the cookie |
| `app/api/state` | read proxy the kill switch polls |
| `app/api/stream/[id]` | SSE relay (EventSource cannot carry the server header) |
| `app/api/actions/[...path]` | allow-listed write proxy: approvals, kill switch, runs, network, unlock/lock |
| `components/` | `ApprovalTicket`, `KillSwitch`, `RunStream`, `SystemBar`, `Histogram`, … |
| `lib/contracts.ts` | TypeScript mirrors of `docs/CONTRACTS.md` |
| `middleware.ts` | page gate: redirect to `/login` without a session cookie |

## Trade-offs (deliberate, documented)

- The session cookie holds `HMAC(APP_SECRET, "c5-session:" + OPERATOR_PASSWORD)`,
  not the password. One shared operator credential, no per-user identity — a real
  deployment wants SSO here.
- `middleware.ts` only checks that the cookie exists (edge runtime has no
  `node:crypto`); route handlers verify the HMAC and all writes re-check it.
- The run stream is relayed through a route handler instead of the browser
  reaching FastAPI, so there is no CORS change and no credential on the client.
