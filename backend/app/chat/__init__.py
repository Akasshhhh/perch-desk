"""C6 chat copilot: read tools, deterministic refusals, confirm cards.

Nothing in this package can raise a limit, switch a network, approve an order or
touch a key. Reads are as_of-safe; writes are intents that need a UI confirm card
and then run through the same gate/approvals/kill paths as everything else.
"""
