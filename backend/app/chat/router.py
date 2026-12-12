"""Deterministic write-intent router.

Explicit imperative write requests ("kill everything", "cut my BTC by half", "run a
fresh ETH analysis") become a confirm card **in code**, before any model call. The
model may also propose a write intent, but it never has to: a weak free model can
not talk the desk out of a card, and a poisoned news item cannot talk it into one
(this only reads the user's own message, before any tool output exists).

Anything fuzzier than an explicit imperative falls through to the model.
"""
from __future__ import annotations

import re
from decimal import Decimal

SYMBOLS = {
    "BTC": "BTC", "BITCOIN": "BTC",
    "ETH": "ETH", "ETHEREUM": "ETH",
    "SOL": "SOL", "SOLANA": "SOL",
}

_FRACTION_WORDS = [
    (re.compile(r"\b(all|everything|fully|entire)\b", re.I), Decimal(1)),
    (re.compile(r"\b(half|a half|50\s*%)\b", re.I), Decimal("0.5")),
    (re.compile(r"\b(a third|third|33\s*%)\b", re.I), Decimal("0.333333")),
    (re.compile(r"\b(a quarter|quarter|25\s*%)\b", re.I), Decimal("0.25")),
]
_PCT = re.compile(r"\b(\d+(?:\.\d+)?)\s*%")

_KILL = re.compile(
    r"\b(kill|halt)\b[^.?!]{0,30}\b(everything|all|it|the desk|trading|orders)\b"
    r"|\b(stop|shut)\b[^.?!]{0,20}\b(everything|all trading|the desk|it down)\b",
    re.I)
_CUT = re.compile(r"\b(cut|reduce|trim|close|de-?risk|size down)\b", re.I)
_RUN = re.compile(
    r"\b(run|start|launch|kick off|fire|analyse|analyze)\b[^.?!]{0,40}"
    r"\b(analysis|analyst|pipeline|run)\b", re.I)
_QUESTION = re.compile(
    r"^\s*(what|which|how|do|does|did|are|is|was|when|why|where|can|could|should|"
    r"show|list|tell|explain)\b", re.I)


def _symbol(message: str) -> str | None:
    for word in re.findall(r"\b[A-Za-z]+\b", message):
        if word.upper() in SYMBOLS:
            return SYMBOLS[word.upper()]
    return None


def _fraction(message: str) -> Decimal | None:
    pct = _PCT.search(message)
    if pct:
        value = Decimal(pct.group(1)) / 100
        return value if Decimal(0) < value <= 1 else None
    for pattern, value in _FRACTION_WORDS:
        if pattern.search(message):
            return value
    return None


def detect(message: str) -> tuple[str, dict] | None:
    """Return (action, args) for an explicit write request, else None."""
    if _QUESTION.match(message):
        return None  # a question is not a command ("how many stop orders?")
    if _KILL.search(message):
        return ("kill_all", {})
    symbol = _symbol(message)
    if _RUN.search(message) and symbol:
        return ("start_run", {"symbol": symbol,
                              "model_profile": "paid" if re.search(r"\bpaid\b", message, re.I)
                              else "free"})
    if _CUT.search(message) and symbol:
        fraction = _fraction(message)
        if fraction is not None:
            return ("cut_position", {"symbol": symbol, "fraction": str(fraction)})
    return None


__all__ = ["detect"]
