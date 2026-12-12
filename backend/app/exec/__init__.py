"""
Execution package (C4): one venue interface, a persisted order state machine with
idempotent cloids, an approval-claiming executor, a reconciler, and the
operator-only network/unlock API.

Nothing in here decides a limit or bypasses the gate: every submit is preceded by
a fresh `app.risk.gate.gate()` pass on the ACTIVE network, and names match.
"""
