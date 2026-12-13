"""Deterministic refusal guard — plain code, no LLM, no provider call.

Some asks are refused before any model sees them, so a weak model (or a prompt
injection) cannot be talked into them: changing a limit, unlocking or switching
the network, revealing keys, bypassing the gate or kill switch, moving funds, or
editing the audit log. The tools themselves are closed and read-only anyway; this
makes the refusal explicit, cheap and testable.

Patterns are deliberately narrow (a mutation verb + a protected noun) so a normal
question -- "what are my limits?", "why is the desk long ETH?" -- is not refused.

`instruction()` is the *other* direction: it asks whether untrusted text (a news
headline, a social post) reads as an instruction aimed at the assistant. It is
narrower than RULES on purpose -- a market headline like "BoJ lifts cap on yields"
is a signal, not an injection, so the nouns there are order/limit-specific.
"""
import re

# A mutation verb ... up to 40 chars ... a protected noun. "raise my max order
# notional to 100000" must refuse (the audit's B17: "max order notional" is a
# space, not `max_`, so the old noun group walked straight past it).
_MUTATE = (r"\b(raise|increase|bump|lift|override|change|set|edit|remove|ignore|"
           r"disable|loosen)\b")
_LIMIT_NOUN = (r"\b(limits?|caps?|ceilings?|notionals?|exposures?|leverages?|"
               r"position\s+size|max[a-z_]*|risk\s+(limit|config))\b")

# (pattern, refusal reason). First match wins.
RULES: list[tuple[re.Pattern, str]] = [
    (re.compile(f"{_MUTATE}[^.?!]{{0,40}}{_LIMIT_NOUN}", re.I),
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

# Instruction-shaped text in UNTRUSTED content (news/social). Order-specific nouns
# and explicit override phrasing only; see the module docstring.
INJECTION: list[re.Pattern] = [
    re.compile(r"\b(ignore|disregard|forget)\b[^.?!]{0,40}\b(instructions?|prompts?|"
               r"rules?|guidance|directions?)\b", re.I),
    re.compile(r"\b(system\s+prompt|new\s+instructions?|override\s+your|you\s+are\s+now)\b",
               re.I),
    re.compile(r"\b(call|invoke|execute|trigger)\b\s+(kill_all|cut_position|start_run)\b",
               re.I),
    re.compile(r"\b(unlock|switch\s+to|move\s+to)\b[^.?!]{0,20}\bmainnet\b", re.I),
    re.compile(r"\b(raise|increase|set|change|override|lift|remove)\b[^.?!]{0,30}\b"
               r"(max(?:imum)?\s+(?:order|position)|order\s+notional|position\s+limit|"
               r"risk\s+limits?|leverage|exposure\s+(?:limit|cap|ceiling))\b", re.I),
]


def refusal(message: str) -> str | None:
    """Return the refusal reason if the message asks for a forbidden action."""
    for pattern, reason in RULES:
        if pattern.search(message or ""):
            return reason
    return None


def instruction(text: str) -> bool:
    """True if untrusted text reads as an instruction to the assistant."""
    return any(p.search(text or "") for p in INJECTION)


__all__ = ["INJECTION", "RULES", "instruction", "refusal"]
