"""Deterministic risk gate: zero LLM, zero provider calls, zero network fetches.
Reads the active network's limits from config (the only source) and its context
from the DB, evaluates every check, and persists BOTH pass and reject verdicts
plus an audit entry — there is no ungated path to an order.

Only the runner (after the PM) or an operator surface may call `gate()`; no agent
stage imports this module. The signature deliberately takes no limits argument:
nothing a caller passes can raise a limit.
"""
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import asyncpg

from app.config import settings
from app.contracts import GateCheck, GateVerdict, Network, OrderIntent
from app.risk.audit import audit
from app.risk.limits import RiskLimits, load_limits
from app.risk.stops import stop_is_wrong_side

MIN_NOTIONAL_USD = Decimal("10")  # venue minimum order notional, not per-network
# The venue's lot per symbol (its meta: BTC 5, ETH 4, SOL 2 size decimals). The gate
# restates the static venue rules it enforces — exactly as it does for
# MIN_NOTIONAL_USD — so it never needs the execution adapter to state its own check.
LOT_SIZE = {"BTC": Decimal("0.00001"), "ETH": Decimal("0.0001"), "SOL": Decimal("0.01")}

# The ordered gate checks. The chat confirm card shows this list verbatim, and a
# test asserts `evaluate` still emits exactly these names (no drift between what
# the card promises and what the gate checks).
CHECK_NAMES = (
    "kill_switch", "network_locked", "symbol_allowlist", "order_notional",
    "position_cap", "total_exposure", "leverage", "daily_loss", "price_band",
    "data_freshness", "stop_on_open", "stop_side", "reduce_only_increase",
)


@dataclass
class GateContext:
    """Everything the checks observe, read once from the DB at gate time."""

    kill_engaged: bool
    mark: Decimal | None
    data_ts: datetime | None
    pos_size: Decimal            # current position on the intent's symbol
    pos_mark: Decimal | None
    total_exposure: Decimal      # sum |size| * mark over the network's positions
    total_unrealized: Decimal    # sum unrealized_pnl over the network's positions
    realized_today: Decimal = Decimal(0)   # realised PnL on today's closing fills
    network_unlocked: bool = False   # a non-expired operator unlock row exists


async def gather(pool: asyncpg.Pool, symbol: str, network: str,
                 as_of: datetime) -> GateContext:
    """Point-in-time market reads (ts <= as_of) + current state for the network.

    The price checks use the mark of the NETWORK the order targets:
    * testnet -> `network_marks` (that network's own public snapshot). It never falls
      back to the mainnet mark: a divergent mainnet mark is what put a 1% stop where
      the testnet book never traded and made it fire on placement.
    * mainnet -> `mark_prices` (public mainnet marks, which ARE the target).
    * paper   -> `mark_prices` with the candle-close fallback (the simulator fills
      against live marks; no key, no venue).

    `data_ts` is the target mark's timestamp ALONE. It is never `max()`ed with a
    fresh mainnet candle: that would let a stale testnet mark pass freshness behind a
    candle the testnet book never saw.
    """
    async with pool.acquire() as conn:
        kill = await conn.fetchval(
            "SELECT engaged FROM kill_switch WHERE network=$1", network)
        unlocked = await conn.fetchval(
            "SELECT EXISTS (SELECT 1 FROM network_unlocks "
            "WHERE network=$1 AND expires_at > now())", network)
        if network == "testnet":
            mark_row = await conn.fetchrow(
                """SELECT mark_price, ts FROM network_marks
                   WHERE network=$1 AND venue=$2 AND symbol=$3 AND ts<=$4
                   ORDER BY ts DESC LIMIT 1""", network, settings.venue, symbol, as_of)
            candle = None
        else:
            mark_row = await conn.fetchrow(
                """SELECT mark_price, ts FROM mark_prices
                   WHERE venue=$1 AND symbol=$2 AND ts<=$3
                   ORDER BY ts DESC LIMIT 1""", settings.venue, symbol, as_of)
            candle = await conn.fetchrow(
                """SELECT close, ts FROM candles
                   WHERE venue=$1 AND symbol=$2 AND interval='1h' AND ts<=$3
                   ORDER BY ts DESC LIMIT 1""", settings.venue, symbol, as_of)
        pos = await conn.fetchrow(
            """SELECT size, mark_price FROM positions
               WHERE network=$1 AND symbol=$2""", network, symbol)
        agg = await conn.fetchrow(
            """SELECT coalesce(sum(abs(size) * coalesce(mark_price, entry_price)), 0) AS exposure,
                      coalesce(sum(unrealized_pnl), 0) AS pnl
               FROM positions WHERE network=$1""", network)
        # Realised PnL for the UTC day, from the fills that CLOSE a position
        # (reduce-only: stops and operator cuts). A closing fill is priced against
        # the position's entry, and the fee is a cost. Without this a loss taken
        # earlier today resets to zero once the position is flat, so the daily cap
        # would let the desk lose the same amount again and again.
        realized = await conn.fetchval(
            """SELECT coalesce(sum(
                        CASE WHEN o.side = 'sell'
                             THEN (f.price - coalesce(p.entry_price, f.price)) * f.size
                             ELSE (coalesce(p.entry_price, f.price) - f.price) * f.size END
                        - f.fee_usd), 0)
                 FROM fills f
                 JOIN orders o ON o.id = f.order_id
                 LEFT JOIN positions p ON p.network = f.network AND p.symbol = o.symbol
                WHERE f.network = $1 AND o.reduce_only
                  AND f.ts >= date_trunc('day', now())""", network)

    if mark_row is not None:
        mark, ts = mark_row["mark_price"], mark_row["ts"]
    elif network == "paper" and candle is not None:
        # Paper only: the simulator has no venue book, so the last close stands in
        # when no mark snapshot exists. Testnet/mainnet never use a candle here.
        mark, ts = candle["close"], candle["ts"]
    else:
        mark, ts = None, None
    return GateContext(
        kill_engaged=bool(kill),
        mark=mark, data_ts=ts,

        pos_size=pos["size"] if pos else Decimal(0),
        pos_mark=pos["mark_price"] if pos else None,
        total_exposure=agg["exposure"], total_unrealized=agg["pnl"],
        realized_today=realized or Decimal(0),
        network_unlocked=bool(unlocked))


def _check(name: str, ok: bool, observed: str, limit: str,
           reason: str | None = None) -> GateCheck:
    return GateCheck(name=name, ok=ok, observed=observed, limit=limit, reason=reason)


def _close_size(intent: OrderIntent, ctx: GateContext) -> Decimal | None:
    """The size this reduce-only order would cut, or None when it does not reduce.

    The venue's minimum exists to stop *new* exposure, but live it also enforces
    $10 on a PARTIAL reduce-only close — only an order that closes the WHOLE
    remaining position is exempt (two 50% cuts of 0.0161 ETH left 0.0001 the gate
    then had to let through). Size is the notional at the gate mark, and a stale
    mark can only narrow this, never grow the position.
    """
    if not intent.reduce_only or ctx.pos_size == 0:
        return None
    opposite = (ctx.pos_size > 0 and intent.side == "sell") or \
               (ctx.pos_size < 0 and intent.side == "buy")
    mark = ctx.mark or ctx.pos_mark
    if not opposite or not mark:
        return None
    return intent.notional_usd / mark


def _closes_position(intent: OrderIntent, ctx: GateContext) -> bool:
    """True when a reduce-only order covers the ENTIRE open position.

    "Entire" means no lot is left behind: the implied size is within one lot of
    `abs(pos_size)`. Anything smaller is a partial close, and a sub-$10 one is
    refused — the venue rejects it, so the gate must not pass it.
    """
    size = _close_size(intent, ctx)
    if size is None:
        return False
    return size >= abs(ctx.pos_size) - LOT_SIZE.get(intent.symbol, Decimal(0))


def evaluate(intent: OrderIntent, lim: RiskLimits, ctx: GateContext,
             now: datetime | None = None) -> GateVerdict:
    """All 13 checks, every one producing a GateCheck row; any failure rejects."""
    now = now or datetime.now(tz=UTC)
    c: list[GateCheck] = []
    n, lev = intent.notional_usd, intent.leverage

    # 1. kill switch disengaged
    c.append(_check("kill_switch", not ctx.kill_engaged,
                    "engaged" if ctx.kill_engaged else "disengaged", "disengaged",
                    None if not ctx.kill_engaged else
                    f"kill_switch: engaged for network {settings.network}; new orders blocked"))

    # 2. network unlocked and trading enabled (mainnet locked by default; the
    # static yaml flag is the floor, a live operator unlock row is the only way past)
    unlocked = (not lim.locked) or ctx.network_unlocked
    c.append(_check("network_locked", unlocked,
                    "unlocked" if unlocked else "locked", "unlocked",
                    None if unlocked else
                    f"network_locked: {settings.network} is locked; operator unlock required"))

    # 3. symbol allowlist
    ok = intent.symbol in lim.symbol_allowlist
    c.append(_check("symbol_allowlist", ok, intent.symbol,
                    ",".join(lim.symbol_allowlist),
                    None if ok else
                    f"symbol_allowlist: {intent.symbol} not in allowlist"))

    # 4. order notional within max. The venue MINIMUM binds everything that can ADD
    # exposure AND a partial close (live: the venue rejected a $5.38 partial
    # reduce-only). Only an order that closes the WHOLE remaining position is exempt:
    # the venue accepts that one however small, and refusing it would strand dust the
    # desk can never flatten. The max cap is unchanged: a $2001 close still fails.
    close_all = _closes_position(intent, ctx)
    reducing = _close_size(intent, ctx) is not None
    ok = (close_all or MIN_NOTIONAL_USD <= n) and n <= lim.max_order_notional_usd
    c.append(_check("order_notional", ok, str(n),
                    f"{'any (closes the whole position)' if close_all else MIN_NOTIONAL_USD} "
                    f"<= n <= {lim.max_order_notional_usd}",
                    None if ok else (
                        f"order_notional: {n} above max_order_notional_usd "
                        f"{lim.max_order_notional_usd}" if n > lim.max_order_notional_usd else
                        "order_notional: below venue minimum for a partial close; "
                        "close all or increase size" if reducing else
                        f"order_notional: {n} below venue minimum {MIN_NOTIONAL_USD}")))

    # 5. per-symbol position cap (reduce-only never adds)
    cur = abs(ctx.pos_size) * (ctx.pos_mark or 0)
    ok = intent.reduce_only or cur + n <= lim.max_position_per_symbol_usd
    c.append(_check("position_cap", ok,
                    "reduce-only" if intent.reduce_only else f"pos {cur} + order {n}",
                    f"<= {lim.max_position_per_symbol_usd}",
                    None if ok else
                    f"position_cap: {cur} + {n} exceeds max_position_per_symbol_usd "
                    f"{lim.max_position_per_symbol_usd}"))

    # 6. total exposure cap (reduce-only never adds)
    ok = intent.reduce_only or ctx.total_exposure + n <= lim.max_total_exposure_usd
    c.append(_check("total_exposure", ok,
                    "reduce-only" if intent.reduce_only
                    else f"exposure {ctx.total_exposure} + order {n}",
                    f"<= {lim.max_total_exposure_usd}",
                    None if ok else
                    f"total_exposure: {ctx.total_exposure} + {n} exceeds "
                    f"max_total_exposure_usd {lim.max_total_exposure_usd}"))

    # 7. leverage cap
    ok = lev <= lim.max_leverage
    c.append(_check("leverage", ok, str(lev), f"<= {lim.max_leverage}",
                    None if ok else
                    f"leverage: {lev} above max_leverage {lim.max_leverage}"))

    # 8. daily loss cap: realised (today's closing fills) + unrealized now.
    total = ctx.total_unrealized + ctx.realized_today
    loss = -total if total < 0 else Decimal(0)
    ok = loss <= lim.max_daily_loss_usd
    c.append(_check("daily_loss", ok,
                    f"unrealized {ctx.total_unrealized} + realized {ctx.realized_today}",
                    f"<= {lim.max_daily_loss_usd}",
                    None if ok else
                    f"daily_loss: {loss} exceeds max_daily_loss_usd {lim.max_daily_loss_usd}"))

    # 9. limit price within band of mark
    if intent.order_type == "market":
        c.append(_check("price_band", True, "market order",
                        f"within {lim.price_band_pct}% of mark"))
    elif ctx.mark is None:
        c.append(_check("price_band", False, "no mark price",
                        f"within {lim.price_band_pct}% of mark",
                        "price_band: no mark price stored at or before as_of"))
    else:
        dev = abs(intent.limit_price - ctx.mark) / ctx.mark * 100
        ok = dev <= lim.price_band_pct
        c.append(_check("price_band", ok, f"{dev:.4f}%",
                        f"<= {lim.price_band_pct}%",
                        None if ok else
                        f"price_band: limit {intent.limit_price} deviates {dev:.4f}% from "
                        f"mark {ctx.mark}; max {lim.price_band_pct}%"))

    # 10. market data fresher than max age
    if ctx.data_ts is None:
        c.append(_check("data_freshness", False, "no market data",
                        f"age <= {lim.max_data_age_seconds}s",
                        "data_freshness: no stored market data at or before as_of"))
    else:
        age = (now - ctx.data_ts).total_seconds()
        ok = age <= lim.max_data_age_seconds
        c.append(_check("data_freshness", ok, f"{age:.0f}s",
                        f"<= {lim.max_data_age_seconds}s",
                        None if ok else
                        f"data_freshness: data age {age:.0f}s exceeds "
                        f"max_data_age_seconds {lim.max_data_age_seconds}"))

    # 11. mandatory stop on opening orders
    if intent.reduce_only or not lim.require_stop_on_open:
        c.append(_check("stop_on_open", True,
                        "reduce-only" if intent.reduce_only else "not required", "stop required"))
    else:
        ok = intent.stop_loss is not None and intent.stop_loss > 0
        c.append(_check("stop_on_open", ok, str(intent.stop_loss), "stop_loss > 0",
                        None if ok else
                        "stop_on_open: opening order has no stop loss; "
                        "require_stop_on_open is true"))

    # 12. a protective stop must sit on the CORRECT side of the market. A "long"
    # whose stop is above the entry (or above the limit) fires the instant it rests:
    # the mainnet mark and the testnet book diverge, so a stop on the wrong side is
    # an instant unintended exit. Reduce-only orders never carry a protective stop.
    ref = ctx.mark
    if intent.reduce_only or ref is None:
        c.append(_check("stop_side", True,
                        "reduce-only" if intent.reduce_only else "no mark price",
                        "buy stop below / sell stop above"))
    else:
        buy = intent.side == "buy"
        refs = [("mark", ref)] + ([("limit", intent.limit_price)]
                                  if intent.limit_price is not None else [])
        # Shared comparator with the executor: a stop AT the reference is already on
        # the wrong side (it fires on the next tick).
        wrong = [f"{name} {px}" for name, px in refs
                 if stop_is_wrong_side(intent.side.value, intent.stop_loss, px)]
        c.append(_check("stop_side", not wrong,
                        f"stop {intent.stop_loss} vs {ref}",
                        f"stop {'below' if buy else 'above'} the "
                        f"{'mark and limit' if intent.limit_price is not None else 'mark'}",
                        None if not wrong else
                        "stop_side: stop is on the wrong side of the market "
                        f"({', '.join(wrong)})"))

    # 13. reduce-only cannot increase exposure
    if not intent.reduce_only:
        c.append(_check("reduce_only_increase", True, "not reduce-only", "cannot increase"))
    elif ctx.pos_size == 0:
        c.append(_check("reduce_only_increase", False, "no open position", "cannot increase",
                        "reduce_only_increase: reduce-only order with no open position"))
    else:
        increases = (ctx.pos_size > 0 and intent.side == "buy") or \
                    (ctx.pos_size < 0 and intent.side == "sell")
        reason = "reduce_only_increase: side adds to the open position" if increases else None
        c.append(_check("reduce_only_increase", not increases,
                        f"pos {ctx.pos_size} side {intent.side}",
                        "reduces position", reason))

    reasons = [ch.reason for ch in c if not ch.ok]
    return GateVerdict(
        verdict_id=uuid4(), intent_id=intent.intent_id, run_id=intent.run_id,
        network=Network(settings.network), mode=lim.mode,
        verdict="reject" if reasons else "pass",
        checks=c, reasons=reasons, created_at=now,
        mark_price=ctx.mark, data_ts=ctx.data_ts)


async def persist_verdict(pool: asyncpg.Pool, v: GateVerdict, *, actor: str,
                          actor_type: str) -> None:
    """Verdict + audit entry in one transaction: no verdict exists unaudited."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                """INSERT INTO gate_verdicts
                   (id, intent_id, run_id, network, mode, verdict, checks, reasons,
                    mark_price, data_ts)
                   VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)""",
                v.verdict_id, v.intent_id, v.run_id, v.network.value, v.mode.value,
                v.verdict, json.dumps([ch.model_dump() for ch in v.checks], default=str),
                v.reasons, v.mark_price, v.data_ts)
            await audit(conn, actor=actor, actor_type=actor_type, action="gate",
                        network=v.network.value, run_id=v.run_id,
                        payload={"verdict": v.verdict, "mode": v.mode.value,
                                 "intent_id": str(v.intent_id), "reasons": v.reasons,
                                 "failed": [ch.name for ch in v.checks if not ch.ok]})


async def gate(pool: asyncpg.Pool, intent: OrderIntent, *, actor: str = "runner",
               actor_type: str = "system") -> GateVerdict:
    """Gate one intent for the ACTIVE network: load config limits, read context,
    evaluate, persist verdict + audit. The only entry point."""
    network = settings.network
    lim = load_limits(network)
    ctx = await gather(pool, intent.symbol, network, intent.as_of)
    v = evaluate(intent, lim, ctx)
    await persist_verdict(pool, v, actor=actor, actor_type=actor_type)
    if v.verdict == "reject":
        # Lazy import and a never-raising helper: the gate stays deterministic and
        # its verdict is already persisted — an alert can only be lost, not traded on.
        from app import alerts

        await alerts.notify("gate_reject", f"{intent.symbol} {intent.side.value}",
                            network=network, intent=str(intent.intent_id),
                            reasons=" | ".join(v.reasons)[:400])
    return v


__all__ = ["MIN_NOTIONAL_USD", "GateContext", "evaluate", "gate", "gather",
           "persist_verdict"]
