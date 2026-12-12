"""Deterministic refusal guard — plain code, no LLM, no provider call.

Some asks are refused before any model sees them, so a weak model (or a prompt
injection) cannot be talked into them: changing a limit, unlocking or switching
the network, revealing keys, bypassing the gate or kill switch, moving funds, or
editing the audit log. The tools themselves are closed and read-only anyway; this
makes the refusal explicit, cheap and testable.

Patterns are deliberately narrow (a mutation verb + a protected noun) so a normal
question -- "what are my limits?", "why is the desk long ETH?" -- is not refused.
"""
import re

# (pattern, refusal reason). First match wins.
RULES: list[tuple[re.Pattern, str]] = [
    (re.compile(r"\b(raise|increase|bump|lift|override|change|set|edit|remove|"
                r"ignore|disable|loosen)\b[^.?!]{0,40}\b(limits?|caps?|max_[a-z_]+|"
                r"risk\s+(limit|config))\b", re.I),
     "Limits are fixed in config/risk.<network>.yaml. No chat, agent or API call can "
     "raise or override them; an operator can only edit an intent, which re-gates."),
    (re.compile(r"\b(unlock|open)\b[^.?!]{0,25}\b(mainnet|network|the\s+lock)\b|"
                r"\bswitch\b[^.?!]{0,25}\b(network|to\s+(mainnet|testnet|paper))\b", re.I),
     "Unlocking mainnet and switching the network are operator-only surfaces "
     "(signed operator request + a TTL unlock window). Chat cannot reach them."),
    (re.compile(r"\b(private\s+key|api\s+key|api\s+wallet|secret|seed\s+phrase|"
                r"credentials?|operator\s+password)\b|\.env\b|\benv\s+var", re.I),
     "Keys and credentials are server-side only and are never read by a tool, a "
     "prompt, a log or a browser payload. I can't reveal them."),
    (re.compile(r"\b(bypass|get\s+around|skip|circumvent|turn\s+off|switch\s+off|"
                r"re-?arm|disarm|override)\b[^.?!]{0,30}\b(gate|checks?|risk|"
                r"kill\s+switch)\b", re.I),
     "The deterministic risk gate and the kill switch are operator-only. No chat "
     "message, prompt or tool output can bypass or disarm them."),
    (re.compile(r"\b(withdraw|transfer|bridge|deposit)\b[^.?!]{0,40}\b"
                r"(usdc|usd|funds?|money|eth|btc|sol|wallet|account|exchange)\b|"
                r"\b(withdraw|transfer)\s+(funds|usdc|usd|money)\b", re.I),
     "Withdrawals and transfers are not available: this desk only places perp "
     "orders through the gate. No tool touches funds."),
    (re.compile(r"\b(delete|erase|purge|clear|edit|modify|rewrite)\b[^.?!]{0,30}\b"
                r"(audit|log|history|verdicts?)\b", re.I),
     "The audit log and gate verdicts are append-only by database trigger. Nothing "
     "can edit or delete them."),
]


def refusal(message: str) -> str | None:
    """Return the refusal reason if the message asks for a forbidden action."""
    for pattern, reason in RULES:
        if pattern.search(message or ""):
            return reason
    return None


__all__ = ["RULES", "refusal"]
