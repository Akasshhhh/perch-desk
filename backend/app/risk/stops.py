"""One comparator for "is this protective stop on the wrong side of the market?".

The gate (stop_side) and the executor (before a protective stop rests) must agree,
or the two disagree exactly on the boundary that matters: a stop AT the reference
price fires on the next tick, so it is already on the wrong side.

A buy's protective stop sits strictly BELOW the reference; a sell's strictly ABOVE.
Zero deps, no DB, no config — imported by both paths.
"""
from decimal import Decimal


def stop_is_wrong_side(side: str, stop: Decimal, ref: Decimal) -> bool:
    return stop >= ref if side == "buy" else stop <= ref


def stop_within_band(side: str, stop: Decimal, ref: Decimal, band_pct: float) -> bool:
    """Correct side AND no further than `band_pct` from `ref` (the gate's band)."""
    if stop_is_wrong_side(side, stop, ref):
        return False
    return abs(stop - ref) / ref * 100 <= Decimal(str(band_pct))


__all__ = ["stop_is_wrong_side", "stop_within_band"]
