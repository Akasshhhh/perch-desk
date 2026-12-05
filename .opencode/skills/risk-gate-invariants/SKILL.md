---
name: risk-gate-invariants
description: Non-negotiable risk gate, limits, audit log, approval, and kill-switch rules. Use before touching the gate, risk config, order approval, audit trail, or kill switch.
---

# Risk gate invariants

## Hard invariants

1. **Zero LLM in the gate.** No model call, prompt, or agent output may decide a limit. Gate is deterministic Python.
2. **Zero LLM in the kill switch.** It must work from UI, chat, and CLI while the LLM provider is down.
3. **Approval is the default.** Auto mode is explicit opt-in per network.
4. **Mainnet is locked by default.** Unlock requires an operator action outside agent/chat paths, then approval mode with tighter limits.
5. **Every intent passes the gate.** No code path submits an order without a persisted `GateVerdict`.
6. **Append-only audit.** Every pass/reject with reason and observed/limit values. Revoke UPDATE/DELETE on the audit table; correct by appending.
7. **Network is explicit.** Every verdict, order, alert, and log line carries the active network.

## Limits (config, separate per network)

`config/risk.paper.yaml`, `config/risk.testnet.yaml`, `config/risk.mainnet.yaml`:

- `symbol_allowlist`: `BTC`, `ETH`, `SOL`
- `max_order_notional_usd`
- `max_position_per_symbol_usd`
- `max_total_exposure_usd`
- `max_leverage`
- `max_daily_loss_usd`
- `price_band_pct` around mark
- `max_data_age_seconds` (stale-data limit)
- `require_stop_on_open` (must be true)
- `mode`: `approval` (default) | `auto`

Mainnet config must be stricter than testnet. Tests assert this.

## Checks (each returns pass/reject + reason)

1. Kill switch armed and not engaged.
2. Network unlocked (mainnet) and trading enabled.
3. Symbol in allowlist.
4. Order notional within max and at/above venue minimum.
5. Position + order within per-symbol cap.
6. Total exposure + order within cap.
7. Leverage within cap.
8. Daily realized+unrealized loss within cap.
9. Limit/mark price within the band.
10. Market data fresher than max age.
11. Opening order has a mandatory stop.
12. Reduce-only orders cannot increase exposure.

## Kill switch

- Cancels all open orders for the active network.
- Optionally flattens positions (explicit flag).
- Blocks new orders until an operator re-arms.
- Reachable from UI button, chat tool, and CLI (`make kill` or equivalent).
- Writes an audit entry with actor and reason.
- Must not depend on the LLM, agent service, or market-data feed to engage.

## Tests

- One unit test per limit proving rejection with the expected reason code.
- Test that a passing intent still requires approval by default.
- Test that kill switch blocks submission with the LLM mocked down.
- Test that mainnet refuses to trade while locked.
- Test that no agent/chat message can raise a limit or unlock mainnet.
