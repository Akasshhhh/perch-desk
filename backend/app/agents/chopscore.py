"""Deterministic funding/OI chop score — pure Python, zero LLM.

v2 formula (v1 per the skill, then term-clipped after the 2026-12-12 test runs
showed v1 saturating at 100 whenever any single component was extreme — every
live run then declined to trade):
    chop = clamp(0, 100,
                 30 * min(abs(funding_z) / 3, 1)
               + 30 * min(abs(oi_change_pct) / 0.10, 1)
               + 20 * min(range_pct / 0.06, 1)
               + 20 * min(funding_flips / 4, 1))

Components over the point-in-time series (all rows ts <= as_of):
  funding_z       latest funding rate vs the 30d deduped series (z-score)
  oi_change_pct   open interest change over the last 24h
  range_pct       (max high - min low) / window-open close over the last 24 hourly candles
  funding_flips   funding sign flips over the last 7d

C1 quirk (STATE.md watch list): the live ctx feed writes intra-hour funding rows
that repeat the on-hour rate. Consecutive equal rates are deduped before any
statistic so they cannot distort the z-score or the flip count.
"""
from datetime import datetime
from decimal import Decimal
from statistics import fmean, pstdev
from uuid import UUID

import asyncpg

from app import tools
from app.contracts import ChopScore

FORMULA_VERSION = "v2"


def dedupe_consecutive(rows: list[dict]) -> list[dict]:
    """Drop rows whose rate equals the previous kept row's rate (intra-hour ctx dups)."""
    out: list[dict] = []
    for r in rows:
        if not out or r["rate"] != out[-1]["rate"]:
            out.append(r)
    return out


def funding_z(series: list[dict]) -> float:
    """Latest rate vs mean/std of the whole (deduped) series; 0 when std is 0."""
    rates = [float(r["rate"]) for r in series]
    if not rates:
        return 0.0
    std = pstdev(rates)
    if std == 0:
        return 0.0
    return (rates[-1] - fmean(rates)) / std


def funding_flips_7d(series: list[dict], as_of: datetime, hours: int = 168) -> int:
    cutoff = as_of.timestamp() - hours * 3600
    window = [float(r["rate"]) for r in series
              if datetime.fromisoformat(r["ts"]).timestamp() >= cutoff]
    flips, last = 0, 0.0
    for rate in window:
        if rate != 0:
            if last and (rate > 0) != (last > 0):
                flips += 1
            last = rate
    return flips


def oi_change_pct(oi_rows: list[dict], as_of: datetime, hours: int = 24) -> float:
    """Signed pct change of open interest across the 24h window (first vs last sample)."""
    cutoff = as_of.timestamp() - hours * 3600
    window = [(datetime.fromisoformat(r["ts"]).timestamp(), float(r["oi"]))
              for r in oi_rows if datetime.fromisoformat(r["ts"]).timestamp() >= cutoff]
    if len(window) < 2 or window[0][1] == 0:
        return 0.0
    return (window[-1][1] - window[0][1]) / window[0][1] * 100


def range_pct(candles: list[dict]) -> float:
    """(max high - min low) / open-of-window close over the given (24h) candles."""
    if not candles:
        return 0.0
    high, low = max(float(c["high"]) for c in candles), min(float(c["low"]) for c in candles)
    base = float(candles[0]["close"])
    if base == 0:
        return 0.0
    return (high - low) / base * 100


def clamp(lo: float, hi: float, v: float) -> float:
    return max(lo, min(hi, v))


def score_from_components(fz: float, oi: float, rng: float, flips: int) -> float:
    """v2: each term is clipped to its weight before summing, so one extreme
    component (e.g. a 21% 24h range) can no longer saturate the whole score —
    the v1 failure seen in the 2026-12-12 test runs (every live run = no_trade).
    Max 100 only when ALL four components are at their extreme."""
    terms = (30 * min(abs(fz) / 3, 1.0),
             30 * min(abs(oi) / 0.10, 1.0),
             20 * min(rng / 0.06, 1.0),
             20 * min(flips / 4, 1.0))
    return round(clamp(0.0, 100.0, sum(terms)), 2)


async def compute(pool: asyncpg.Pool, run_id: UUID, symbol: str,
                  as_of: datetime, candles_limit: int = 24) -> ChopScore:
    """Read the point-in-time series via app/tools (ts <= as_of) and build the ChopScore."""
    candles = await tools.candles(pool, symbol, as_of=as_of, limit=candles_limit)
    funding_rows = await tools.funding(pool, symbol, as_of=as_of)
    oi_rows = await tools.open_interest(pool, symbol, as_of=as_of, limit=48)

    series = dedupe_consecutive(funding_rows)
    fz = funding_z(series)
    flips = funding_flips_7d(series, as_of)
    oi_chg = oi_change_pct(oi_rows, as_of)
    rng = range_pct(candles[-candles_limit:] if candles else [])
    score = score_from_components(fz, oi_chg, rng, flips)

    return ChopScore(
        run_id=run_id, symbol=symbol, as_of=as_of,
        score=Decimal(str(round(score, 2))),
        funding_z=Decimal(str(round(fz, 4))),
        oi_change_pct=Decimal(str(round(oi_chg, 4))),
        range_pct=Decimal(str(round(rng, 4))),
        funding_flips=flips,
        formula_version=FORMULA_VERSION,
        components={"funding_z": fz, "oi_change_pct": oi_chg,
                    "range_pct": rng, "funding_flips": float(flips)},
    )
