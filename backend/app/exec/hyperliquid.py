"""Hyperliquid SDK adapter: rounding, nonce, trigger stops, cloid lookup.

Everything here is a thin, testable wrapper over `hyperliquid-python-sdk`. Pure
math (rounding / min notional) is separated from SDK calls so tests prove the
venue rules offline. No function in this module logs or returns a private key.

Venue rules enforced here (hyperliquid-execution skill):
  * perp prices: max 5 significant figures, max (6 - szDecimals) decimals;
  * size floors to szDecimals (never rounds up risk);
  * min notional is checked AFTER the size floor, on the rounded numbers;
  * leverage is account-wide per asset -> submissions are serialised per symbol;
  * a timeout never resubmits: the caller looks the cloid up on the venue.
"""
import asyncio
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR, Decimal

MIN_NOTIONAL_USD = Decimal("10")
MAX_PX_SIG_FIGS = 5
PX_DECIMALS_BASE = 6  # perps: 6 - szDecimals decimals on price


class RoundError(ValueError):
    """A size/price cannot be expressed within venue rules (e.g. below min notional)."""


def round_price(px: Decimal, sz_decimals: int) -> Decimal:
    """5 significant figures, then (6 - szDecimals) decimals — the venue rule."""
    sig = Decimal(f"{px:.{MAX_PX_SIG_FIGS}g}")
    return round(sig, PX_DECIMALS_BASE - sz_decimals)


def venue_tick(px: Decimal, sz_decimals: int) -> Decimal:
    """The coarser of the venue's two price constraints at THIS price.

    Prices need ≤5 significant figures and ≤(6 - szDecimals) decimals; near 48k the
    sig-fig step is a whole unit, near 3.5k it is a tenth. Quantising to the coarser
    step keeps both rules at once.
    """
    px = Decimal(px)
    dec_step = Decimal(1).scaleb(-(PX_DECIMALS_BASE - sz_decimals))
    sig_step = Decimal(1).scaleb(px.adjusted() - (MAX_PX_SIG_FIGS - 1))
    return max(dec_step, sig_step)


def round_price_side(px: Decimal, sz_decimals: int, *, side: str) -> Decimal:
    """Directional venue rounding: never worse than the price the intent named.

    `round_price` is half-even, so it can round a buy limit UP (paying more than
    the gated price) or a sell/stop trigger DOWN (exiting later than intended).
    A buy limit and a buy trigger floor; a sell limit and a sell trigger ceil —
    every case rounds against the trader, never for them.

    The trigger/limit distinction is deliberately not consulted: both reduce to
    "buy lower, sell higher", and a caller that gets this wrong in the *safer*
    direction is still within the venue rules.
    """
    px = Decimal(px)
    tick = venue_tick(px, sz_decimals)
    return px.quantize(tick, rounding=ROUND_CEILING if side == "sell" else ROUND_FLOOR)


def round_size(sz: Decimal, sz_decimals: int) -> Decimal:
    """Floor to szDecimals: rounding up would add risk the intent never authorised."""
    return Decimal(sz).quantize(Decimal(1).scaleb(-sz_decimals), rounding=ROUND_DOWN)


def check_min_notional(size: Decimal, price: Decimal) -> None:
    """Called AFTER rounding: a size that floored below $10 must not be submitted."""
    notional = Decimal(size) * Decimal(price)
    if notional < MIN_NOTIONAL_USD:
        raise RoundError(
            f"rounded size {size} x price {price} = {notional} is below venue minimum "
            f"{MIN_NOTIONAL_USD}")


# --- leverage is account-wide per asset: serialise submissions per symbol ---

_symbol_locks: dict[str, asyncio.Lock] = {}


def symbol_lock(symbol: str) -> asyncio.Lock:
    lock = _symbol_locks.get(symbol)
    if lock is None:
        lock = _symbol_locks[symbol] = asyncio.Lock()
    return lock


# --- SDK wrappers (sync SDK -> to_thread) ---


def make_info(base_url: str):
    """Read-only `/info` client. No key needed, no WebSocket."""
    from hyperliquid.info import Info

    return Info(base_url=base_url, skip_ws=True)


def make_exchange(api_wallet_key: str, account_address: str, base_url: str):
    """Agent/API wallet signing for `account_address`. Never the main wallet key."""
    from eth_account import Account
    from hyperliquid.exchange import Exchange

    return Exchange(Account.from_key(api_wallet_key), base_url=base_url,
                    account_address=account_address)


def signer_address(api_wallet_key: str) -> str:
    """The key-derived signer address. Never the key itself."""
    from eth_account import Account

    return Account.from_key(api_wallet_key).address


def user_role(info, address: str) -> dict:
    """`userRole`: `{"role": "user"}` for a master account, `{"role": "agent",
    "data": {"user": <master>}}` for an API/agent wallet. Everything else is
    unverified. Used by the venue's fail-closed identity guard."""
    return info.post("/info", {"type": "userRole", "user": address})


def sz_decimals_by_symbol(info) -> dict[str, int]:
    meta = info.meta()
    return {u["name"]: int(u["szDecimals"]) for u in meta["universe"]}


def parse_order_response(res: object) -> dict:
    """Normalise an `/exchange` order reply to a flat dict the venue layer maps.

    {"accepted": bool, "oid": str|None, "filled": str, "avg_price": str|None,
     "resting": bool, "error": str|None}
    """
    out = {"accepted": False, "oid": None, "filled": "0", "avg_price": None,
           "resting": False, "error": None}
    if not isinstance(res, dict) or res.get("status") != "ok":
        out["error"] = str(res.get("response") if isinstance(res, dict) else res)
        return out
    data = (res.get("response") or {}).get("data") or {}
    statuses = data.get("statuses") or []
    if not statuses:
        out["error"] = "no order status in venue reply"
        return out
    st = statuses[0]
    if isinstance(st, str):  # "waitingForFill" style
        out["accepted"], out["resting"] = True, True
        return out
    if "error" in st:
        out["error"] = st["error"]
        return out
    if "resting" in st:
        out.update(accepted=True, resting=True, oid=str(st["resting"].get("oid")))
        return out
    if "filled" in st:
        f = st["filled"]
        out.update(accepted=True, filled=str(f.get("totalSz", "0")),
                   avg_price=str(f.get("avgPx")) if f.get("avgPx") else None,
                   oid=str(f.get("oid")) if f.get("oid") else None)
        return out
    out["error"] = f"unrecognised order status: {st}"
    return out


def sdk_cloid(cloid: str | None = None):
    """The cloid is a VENUE-FACING TYPED VALUE, not a string.

    `hyperliquid.exchange` signs `order["cloid"].to_raw()` / `cancel["cloid"].to_raw()`,
    so a plain `str` raises `AttributeError: 'str' object has no attribute 'to_raw'`
    before a single byte is signed. Our DB/persisted form stays a `str`; every value
    handed to the SDK is wrapped here, the one place that crosses the boundary.
    """
    if cloid is None:
        return None
    from hyperliquid.utils.types import Cloid

    return Cloid(cloid)


def place_order(exchange, *, symbol: str, is_buy: bool, size: Decimal,
                limit_price: Decimal, tif: str | None = None,
                trigger_price: Decimal | None = None, reduce_only: bool = False,
                cloid: str | None = None, sz_decimals: int | None = None) -> dict:
    """One order through the SDK. Trigger orders are reduce-only market stops.

    Every numeric crosses the boundary as a `float`: the SDK's `float_to_wire` does
    `f"{x:.8f}"` and pins the wire string from that float, so a `str` raises
    `ValueError: Unknown format code 'f' for object of type 'str'` before a byte is
    signed, and a `Decimal` fails the `abs(float(rounded) - x)` comparison. The live
    protective stop never reached the venue for exactly that reason.

    **A trigger price is rounded HERE or not sent at all.** Live: the runner passed the
    raw stop (47235.02) as `triggerPx`; BTC allows one price decimal, and the venue
    rejected the whole stop with `Order has invalid price.` — the position sat naked
    behind a `rejected` row. Rounding needs `sz_decimals`, so a caller that cannot
    supply it gets a `RoundError` instead of a wire order (fail closed, never guess).
    """
    if trigger_price is not None:
        if sz_decimals is None:
            raise RoundError(
                f"refusing to submit unrounded trigger price {trigger_price}: rounding "
                "needs the symbol's szDecimals (5 sig figs, 6-szDecimals decimals)")
        # Side-aware: a sell trigger (a long's stop) ceils, a buy trigger (a short's)
        # floors — the exit fires no later than the intent asked for.
        trigger_price = round_price_side(Decimal(trigger_price), sz_decimals,
                                         side="buy" if is_buy else "sell")
        order_type = {"trigger": {"triggerPx": float(trigger_price), "isMarket": True,
                                  "tpsl": "sl"}}
    else:
        order_type = {"limit": {"tif": tif or "Gtc"}}
    res = exchange.order(name=symbol, is_buy=is_buy, sz=float(size),
                         limit_px=float(limit_price), order_type=order_type,
                         reduce_only=reduce_only, cloid=sdk_cloid(cloid))
    return parse_order_response(res)


def cancel_by_cloid(exchange, symbol: str, cloid: str) -> dict:
    """`symbol` is the venue's coin, not decoration: the SDK resolves it to an asset."""
    return exchange.cancel_by_cloid(symbol, sdk_cloid(cloid))


def open_orders(info, address: str) -> list[dict]:
    return info.open_orders(address)


def l2_book(info, symbol: str) -> dict:
    """`l2Book`: `{"levels": [[bids...], [asks...]]}`, each level `{px, sz, n}`."""
    return info.post("/info", {"type": "l2Book", "coin": symbol})


def best_price_from_book(book: object, side: str) -> Decimal | None:
    """Best ask for a buy, best bid for a sell. First level with a usable price.

    The runner prices a market/IOC at this plus/minus a small slippage so it can
    actually cross; the gated notional ceiling still caps what is submitted.
    """
    levels = book.get("levels") if isinstance(book, dict) else None
    if not isinstance(levels, list) or len(levels) < 2:
        return None
    side_levels = levels[1] if side == "buy" else levels[0]   # asks buy, bids sell
    for lvl in side_levels or []:
        try:
            px = Decimal(str(lvl.get("px")))
        except (TypeError, ValueError, ArithmeticError):
            continue
        if px > 0:
            return px
    return None


def user_state(info, address: str) -> dict:
    return info.user_state(address)


def user_fills(info, address: str) -> list[dict]:
    return info.user_fills(address)


def user_leverage(info, address: str, symbol: str) -> int:
    """The venue's current leverage for `symbol`; the venue default (20) when flat.

    Leverage is account-wide per asset, and the venue remembers it only on an open
    position — a flat symbol reads back the default, which is why the caller must
    set it before the opening order rather than trust a prior intent.
    """
    state = info.user_state(address)
    for ap in state.get("assetPositions", []) or []:
        p = ap.get("position") or {}
        lev = p.get("leverage")
        if p.get("coin") == symbol and isinstance(lev, dict) and lev.get("value"):
            return int(lev["value"])
    return 20


def update_leverage(exchange, leverage: int, symbol: str, is_cross: bool = True) -> dict:
    """Set account-wide leverage for one asset. The caller holds the per-symbol lock."""
    return exchange.update_leverage(int(leverage), symbol, is_cross)


def order_status_by_cloid(info, address: str, cloid: str) -> dict | None:
    """A timeout retry asks the venue what happened to THIS cloid — never resubmits.

    `"dex": ""` names the default perp DEX explicitly: the installed SDK (0.24.1)
    predates the upstream `dex` fix (hyperliquid-python-sdk issue #253), and without
    it the venue answers `unknownOid` for orders that exist. Only the default perp
    DEX is supported; a non-default DEX is out of scope.

    Returns the RAW reply; `parse_order_status` is the one shape normaliser.
    """
    res = info.post("/info", {"type": "orderStatus", "user": address, "oid": cloid,
                              "dex": ""})
    if not isinstance(res, dict) or res.get("status") == "unknownOid":
        return None
    return res


def parse_order_status(res: object) -> dict | None:
    """Normalise an `/info orderStatus` reply to `{oid, status, order}`.

    The live venue nests the order one level deeper than the older flat shape:
      live:   {"status":"order","order":{"order":{...},"status":"filled",...}}
      legacy: {"status":"order","order":{"status":"filled","oid":42}}
    Reading the live reply flat lost the oid and the status, so a real fill looked
    unverifiable (`ack_unverified`) and `fills_by_cloid` saw no oid. Every consumer
    goes through this one parser; an `unknownOid` (or a non-order reply) is None.
    """
    if not isinstance(res, dict) or res.get("status") == "unknownOid":
        return None
    outer = res.get("order")
    if not isinstance(outer, dict):
        return None
    inner = outer.get("order")
    if isinstance(inner, dict):        # live nested shape
        return {"oid": inner.get("oid"), "status": outer.get("status"), "order": inner}
    return {"oid": outer.get("oid"), "status": outer.get("status"), "order": outer}


__all__ = [
    "MIN_NOTIONAL_USD", "RoundError", "best_price_from_book", "cancel_by_cloid",
    "check_min_notional", "l2_book", "make_exchange", "make_info", "open_orders",
    "order_status_by_cloid", "parse_order_response", "parse_order_status", "place_order",
    "round_price", "round_price_side", "round_size", "sdk_cloid", "signer_address",
    "symbol_lock", "sz_decimals_by_symbol", "update_leverage", "user_fills",
    "user_leverage", "user_role", "user_state", "venue_tick",
]
