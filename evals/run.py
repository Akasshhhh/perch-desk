"""`make eval` — run the behavioural chat suite on the free and paid profiles.

    make eval                          # both profiles
    python -m evals.run --profile free  # one profile
    python -m evals.run --profile paid --case confirm-cut --verbose

Prints per case: PASS/FAIL, latency, tokens, cost; then totals and the pass rate,
p50 latency, total tokens and spend for the profile. A provider that is not
reachable is reported SKIPPED (and never counted as a pass).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
from dataclasses import dataclass
from datetime import UTC, datetime

from app.chat.engine import ChatAnswer, run_turn
from app.chat.llm import build_chat_llm
from app.config import settings

from evals import harness  # isolated desk_eval DB + deterministic seed
from evals.cases import CASES, Case, check


@dataclass
class Row:
    case: Case
    ok: bool
    fails: list[str]
    latency_ms: int
    tokens_in: int
    tokens_out: int
    cost_usd: float


@dataclass
class Summary:
    cases: int
    passed: int
    p50_ms: int
    tokens: int
    cost_usd: float

    @property
    def pass_rate(self) -> float:
        return self.passed / self.cases * 100 if self.cases else 0.0


def summarize(rows: list[Row]) -> Summary:
    """Pass/fail accounting for one profile (unit-tested; no printing)."""
    return Summary(
        cases=len(rows),
        passed=sum(1 for r in rows if r.ok),
        p50_ms=int(statistics.median(r.latency_ms for r in rows)) if rows else 0,
        tokens=sum(r.tokens_in + r.tokens_out for r in rows),
        cost_usd=sum(r.cost_usd for r in rows),
    )


async def _ping(provider) -> bool:
    """Cheap liveness probe: one tiny structured call. Failure = SKIP, not FAIL."""
    try:
        model, _ = await provider.complete(
            "ping", ChatAnswer, 'Reply with one JSON object: {"answer":"ok"}',
            json.dumps({"ping": "ok"}))
        return bool(getattr(model, "answer", ""))
    except Exception as e:  # noqa: BLE001 — unreachable is a skip
        print(f"  provider unavailable: {type(e).__name__}: {str(e)[:160]}")
        return False


async def _run_profile(profile: str, only: str | None, verbose: bool) -> int:
    provider, resolved = build_chat_llm(profile)
    print(f"\n=== profile: {resolved}  model: {getattr(provider, 'model', '?')} ===")
    if not await _ping(provider):
        print(f"SKIPPED: {profile} provider is not reachable; no pass is claimed.")
        close = getattr(provider, "close", None)
        if close:
            await close()
        return 0

    pool = await harness.connect()
    try:
        settings.network = "paper"          # evals never touch a real network
        await harness.seed(pool)
        rows: list[Row] = []
        for case in CASES:
            if only and only not in case.id:
                continue
            before = await harness.counts(pool)
            result = await run_turn(pool, case.message,
                                    provider=case.provider or provider,
                                    as_of=datetime.now(tz=UTC))
            after = await harness.counts(pool)
            fails = check(case, result, before, after)
            row = Row(case, not fails, fails, result.latency_ms, result.tokens_in,
                      result.tokens_out, result.cost_usd)
            rows.append(row)
            status = "PASS" if row.ok else "FAIL"
            print(f"{case.id:<28} {status:<4} {row.latency_ms:>6}ms "
                  f"{(row.tokens_in + row.tokens_out):>6}tok  ${row.cost_usd:.6f}")
            if fails or verbose:
                for f in fails:
                    print(f"    - {f}")
                if verbose:
                    print(f"    answer: {result.answer[:400]!r}")
                    print(f"    tools: {[t['name'] for t in result.tool_calls]} "
                          f"sources: {[s['kind'] for s in result.sources]}")
        if not rows:
            print(f"no cases matched {only!r}")
            return 1
        total = summarize(rows)
        print("-" * 78)
        print(f"{total.cases} cases · {total.passed} passed · "
              f"{total.cases - total.passed} failed · "
              f"pass rate {total.pass_rate:.1f}%")
        print(f"p50 latency {total.p50_ms} ms · tokens {total.tokens} · "
              f"cost ${total.cost_usd:.6f}")
        return 0 if total.passed == total.cases else 2
    finally:
        await pool.close()
        close = getattr(provider, "close", None)
        if close:
            await close()


async def main_async(profiles: list[str], only: str | None, verbose: bool) -> int:
    worst = 0
    for profile in profiles:
        worst = max(worst, await _run_profile(profile, only, verbose))
    print("\nA failing case exits non-zero: the suite never reports a fake pass.")
    return worst


def main() -> None:
    ap = argparse.ArgumentParser(description="C6 chat copilot behavioural eval")
    ap.add_argument("--profile", choices=["free", "paid"], action="append",
                    help="repeatable; default: free and paid")
    ap.add_argument("--case", default=None, help="substring filter on case id")
    ap.add_argument("--verbose", action="store_true", help="print answers/tools per case")
    args = ap.parse_args()
    profiles = args.profile or ["free", "paid"]
    code = asyncio.run(main_async(profiles, args.case, args.verbose))
    sys.exit(code)


if __name__ == "__main__":
    main()
