---
name: hyperliquid-execution
description: Hyperliquid Python SDK execution rules for testnet/mainnet/paper: endpoints, agent-wallet signing, rounding, cloid idempotency, venue-resident stops, and restart reconciliation. Use before any Hyperliquid order, signing, network, or reconciliation code.
---

# Hyperliquid execution

## Networks

| Profile | REST | WebSocket |
| --- | --- | --- |
| mainnet | `https://api.hyperliquid.xyz` | `wss://api.hyperliquid.xyz/ws` |
| testnet | `https://api.hyperliquid-testnet.xyz` | `wss://api.hyperliquid-testnet.xyz/ws` |
| paper | mainnet public data only | mainnet public data only |

- One setting selects the network. Default `paper`, then `testnet`. Mainnet starts locked.
- Separate endpoint, key, limits, and DB namespace per network. Testnet fills never mix with mainnet.
- Load only the active network's key. If both env keys are present, fail fast rather than loading both.
- Market data may come from mainnet public endpoints in any mode. Gate price checks use the order's target network.

## Signing

- Use `hyperliquid.exchange.Exchange` from the Python SDK.
- Sign with a trade-only API wallet / agent wallet, never the main wallet private key:
  `Exchange(agent_private_key, account_address=main_wallet_address, base_url=...)`.
- Keys stay server-side: env/secret store. Never in the browser, repo, logs, traces, prompts, or errors.
- Log the wallet address, never the key.

## Rounding and venue rules

- Read `szDecimals` and asset metadata from `info.meta()`; do not hardcode.
- Perp prices: max 5 significant figures and max 6 decimals; round to the venue tick, not a guessed tick.
- Size: floor to `szDecimals` (never round up risk).
- Enforce minimum notional (currently $10) before submitting.
- Fetch nonce/order state from the SDK; never reuse a stale nonce after a timeout.

## Idempotency

- Every order gets a deterministic `cloid` (`0x` + 32 hex chars) derived from intent id + attempt.
- Store `cloid` with a unique constraint per network before submitting.
- On timeout/retry: query by `cloid` first. If it exists, reconcile; never submit a second order.
- Persist state transitions around the submit call so a crash is recoverable.

## Stops and take-profits

- Stops must rest on the venue as reduce-only trigger orders (`reduce_only=True`, trigger price set).
- A stop that lives only in process memory does not count.
- Place the protective stop as part of the open flow; verify it is acknowledged.
- Reducing/closing cancels or resizes the resting stop to avoid an accidental flip.

## Restart reconciliation

1. Load local orders/positions for the active network.
2. Fetch venue open orders, fills, and positions.
3. Diff and report: local-only, venue-only, state mismatch, size/price mismatch.
4. Never silently overwrite local records. Resolve explicitly and append the resolution to the audit log.

## Paper venue

- Same interface, no venue keys required.
- Fills against live marks or recorded marks; store `network='paper'` so it never mixes.
- Paper must run on a clean machine with no paid key and no venue key.

## Tests to keep

- Rounding: tick, lot, min notional.
- `cloid` retry creates one order.
- State machine transitions persist.
- Reconciliation reports a diff.
- Mainnet profile refuses to trade until operator-unlocked.
