"""One venue interface, three targets: paper, testnet, mainnet.

* `PaperVenue` fills against the mark the GATE evaluated (passed in, never
  re-read), at a deterministic fee + slippage in bps. No key, no network.
* `HyperliquidVenue` wraps the SDK: agent-wallet signing, per-symbol serialised
  submissions (leverage is account-wide per asset), read-only while locked.
* `build_venue` constructs a client for the ACTIVE network only. Mainnet with no
  configured key raises here — a mainnet client is never constructed with zero
  keys, and testnet/mainnet keys are never both loaded.
"""
import asyncio
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Protocol

from app.config import settings
from app.exec import hyperliquid as hl
from app.exec.hyperliquid import RoundError

# Paper mirrors the venue's own meta (BTC 5, ETH 4, SOL 2). The real adapter reads
# `info.meta()`; paper needs no key so it carries the same numbers statically.
PAPER_SZ_DECIMALS = {"BTC": 5, "ETH": 4, "SOL": 2}


class VenueError(RuntimeError):
    pass


class SubmitTimeout(RuntimeError):
    """One SDK venue call outlived `VENUE_SUBMIT_TIMEOUT_S` (default 30 s).

    Live, a single submit hung for 13 minutes: the row sat `submitted`, the caller
    waited, and nothing else could happen. `asyncio.wait_for` cannot kill the worker
    thread, so the SDK call may STILL reach the venue after we stop waiting. That is
    why this is deliberately NOT a `TimeoutError`/`VenueError`: the executor must
    DEFER (ask the venue by cloid, keep the row and its cloid, never resubmit) rather
    than expire the row and free the cloid for a second order.
    """


@dataclass(frozen=True)
class VenueOrder:
    network: str
    symbol: str
    side: str                    # buy | sell
    size: Decimal
    price: Decimal | None        # limit price; None for a market order
    order_type: str              # market | limit
    tif: str = "Gtc"
    reduce_only: bool = False
    cloid: str = ""
    trigger_price: Decimal | None = None
    # Opening orders carry the intent's leverage; the venue sets it before the
    # submit. None (stops, reduce-only, paper) means "leave the venue leverage".
    leverage: Decimal | None = None


@dataclass
class VenueAck:
    accepted: bool
    ack_ts: datetime
    venue_oid: str | None = None
    filled_size: Decimal = Decimal(0)
    avg_price: Decimal | None = None
    fee_usd: Decimal = Decimal(0)
    resting: bool = False
    venue_fill_id: str | None = None
    reject_reason: str | None = None


class Venue(Protocol):
    """The only surface the executor and reconciler use."""

    network: str
    # True when the venue has an independent ledger the executor can ask, so a fill
    # ack is a CLAIM that must be verified before a fill/position is written (live: a
    # testnet IOC acked filled and the venue later knew no such oid and no fills).
    # Paper's ack IS its fill — there is nothing to ask, nothing to contradict.
    verify_ack: bool

    async def sz_decimals(self, symbol: str) -> int: ...
    async def best_price(self, symbol: str, side: str) -> Decimal | None: ...
    async def submit(self, order: VenueOrder) -> VenueAck: ...
    async def cancel(self, cloid: str, symbol: str) -> bool: ...
    async def open_orders(self) -> list[dict]: ...
    async def positions(self) -> list[dict]: ...
    async def account(self) -> dict: ...
    async def order_status_by_cloid(self, cloid: str) -> dict | None: ...
    async def fills_by_cloid(self, cloid: str) -> list[dict]: ...
    async def fills(self) -> list[dict]: ...   # the account's fills: reconcile's ledger
    async def aclose(self) -> None: ...


# --- paper ---


class PaperVenue:
    """Deterministic simulator. `marks` is {symbol: (mark_price, mark_ts)} taken
    from the gate verdict — the ONLY price this venue ever sees (no look-ahead)."""

    network = "paper"
    verify_ack = False   # the paper ack is the fill; no external ledger to contradict it

    def __init__(self, marks: dict[str, tuple[Decimal, datetime]] | None = None,
                 *, fee_bps: str | None = None, slippage_bps: str | None = None,
                 sz_decimals: dict[str, int] | None = None):
        self.marks = marks or {}
        self.fee_bps = Decimal(fee_bps if fee_bps is not None else settings.paper_fee_bps)
        self.slippage_bps = Decimal(
            slippage_bps if slippage_bps is not None else settings.paper_slippage_bps)
        self._sz = dict(sz_decimals or PAPER_SZ_DECIMALS)
        self.resting: dict[str, VenueOrder] = {}   # what the paper "venue" holds live

    async def sz_decimals(self, symbol: str) -> int:
        return self._sz[symbol]

    async def best_price(self, symbol: str, side: str) -> Decimal | None:
        """Paper has no book: the gate mark is its only price (no look-ahead)."""
        mark, _ts = self.marks.get(symbol, (None, None))
        return Decimal(mark) if mark is not None else None

    async def submit(self, order: VenueOrder) -> VenueAck:
        now = datetime.now(tz=UTC)
        mark, _mark_ts = self.marks.get(order.symbol, (None, None))
        if mark is None:
            return VenueAck(accepted=False, ack_ts=now,
                            reject_reason=f"paper: no gate mark for {order.symbol}")
        sz_dec = await self.sz_decimals(order.symbol)
        slip = self.slippage_bps / Decimal(10000)
        ref = hl.round_price(mark * (1 + slip if order.side == "buy" else 1 - slip), sz_dec)

        if order.trigger_price is not None:
            # A stop rests on the venue until the market reaches it.
            self.resting[order.cloid] = order
            return VenueAck(accepted=True, ack_ts=now, resting=True,
                            venue_oid=f"paper-{order.cloid[-8:]}")

        if order.order_type == "limit" and order.price is not None:
            crosses = (order.side == "buy" and order.price >= ref) or \
                      (order.side == "sell" and order.price <= ref)
            if not crosses:
                self.resting[order.cloid] = order
                return VenueAck(accepted=True, ack_ts=now, resting=True,
                                venue_oid=f"paper-{order.cloid[-8:]}")

        fill_px = hl.round_price(ref, sz_dec)
        fee = fill_px * order.size * self.fee_bps / Decimal(10000)
        return VenueAck(accepted=True, ack_ts=now, venue_oid=f"paper-{order.cloid[-8:]}",
                        filled_size=order.size, avg_price=fill_px, fee_usd=fee,
                        venue_fill_id=f"{order.cloid}:0")

    async def cancel(self, cloid: str, symbol: str = "") -> bool:
        """Cancel a resting paper order by cloid. Paper state lives in `orders`,
        so this is the in-process mirror of the venue cancel the kill pass makes."""
        self.resting.pop(cloid, None)
        return True

    async def open_orders(self) -> list[dict]:
        return []  # paper state lives in `orders`; reconcile special-cases paper

    async def positions(self) -> list[dict]:
        return []

    async def account(self) -> dict:
        return {"network": "paper", "note": "paper equity lives in the positions table"}

    async def order_status_by_cloid(self, cloid: str) -> dict | None:
        return None

    async def fills_by_cloid(self, cloid: str) -> list[dict]:
        return []   # paper fills are already recorded by the ack path

    async def fills(self) -> list[dict]:
        return []   # paper has no external fill ledger to diff against

    async def aclose(self) -> None:
        return None


# --- hyperliquid (testnet / mainnet) ---


@dataclass(frozen=True)
class Credentials:
    """`repr=False` on the key: this object ends up in tracebacks and exception
    text, and the key must never be printed (hyperliquid-execution skill)."""

    network: str
    account_address: str
    api_wallet_key: str = field(repr=False)
    base_url: str


def load_credentials(network: str) -> Credentials:
    """Read ONLY the active network's key. Both key sets configured -> fail closed:
    testnet and mainnet keys must never be loaded together."""
    env = os.environ
    testnet_key = env.get("HL_TESTNET_API_WALLET_KEY", "").strip()
    mainnet_key = env.get("HL_MAINNET_API_WALLET_KEY", "").strip()
    if testnet_key and mainnet_key:
        raise VenueError("HL_TESTNET_API_WALLET_KEY and HL_MAINNET_API_WALLET_KEY are both "
                         "set; refusing to load either (networks must never share a process)")
    if network == "testnet":
        key, addr = testnet_key, env.get("HL_TESTNET_ACCOUNT_ADDRESS", "").strip()
        base = settings.hl_testnet_rest_url
    elif network == "mainnet":
        key, addr = mainnet_key, env.get("HL_MAINNET_ACCOUNT_ADDRESS", "").strip()
        base = settings.hl_mainnet_rest_url
    else:
        raise VenueError(f"no venue credentials for network {network}")
    if not key or not addr:
        raise VenueError(f"{network} venue key/address not configured")
    return Credentials(network=network, account_address=addr, api_wallet_key=key,
                       base_url=base)


def verify_identity(info, account_address: str, api_wallet_key: str) -> None:
    """Fail closed unless `account_address` is a MASTER account and the key signs
    for it. Reads (`/info`) use this address, so an API-agent address here made
    every read empty (`unknownOid`, 0 fills, 0 open orders) while orders signed by
    the same agent key really executed on the master. The agent only signs; the
    master owns the account and the reads.
    """
    def role_of(addr: str) -> tuple[str | None, dict]:
        try:
            res = hl.user_role(info, addr)
        except Exception as exc:   # any lookup failure is fatal: no silent proceed
            raise VenueError(
                f"identity check failed: userRole({addr}) lookup error "
                f"({type(exc).__name__}); refusing to trade on an unverified account"
            ) from exc
        if not isinstance(res, dict):
            raise VenueError(f"identity check failed: userRole({addr}) returned {res!r}")
        data = res.get("data")
        return res.get("role"), data if isinstance(data, dict) else {}

    account = account_address.lower()
    try:
        signer = hl.signer_address(api_wallet_key).lower()
    except Exception as exc:
        raise VenueError("configured API wallet key does not derive a signer address") from exc

    account_role, _ = role_of(account)
    if account_role != "user":
        raise VenueError(
            f"account address {account_address} is an API agent (userRole="
            f"{account_role!r}), not a master account: /info reads would be empty while "
            "signed orders execute on the master. Use the master account address and "
            "keep the agent key as the signer")
    if signer == account:
        return   # the master signs for itself: valid
    signer_role, signer_data = role_of(signer)
    if signer_role != "agent" or str(signer_data.get("user", "")).lower() != account:
        raise VenueError(
            f"signer {signer} is not an API agent of account {account_address} "
            f"(userRole={signer_role!r}, data.user={signer_data.get('user')}); refusing "
            "to sign orders for this account")


class HyperliquidVenue:
    """SDK-backed venue. `read_only` refuses every write — mainnet stays read-only
    until an operator unlock row exists (checked by the caller)."""

    verify_ack = True   # a fill ack is verified against `/info` before it is recorded

    def __init__(self, creds: Credentials, *, read_only: bool = True,
                 info=None, exchange=None):
        self.network = creds.network
        self._creds = creds
        self.read_only = read_only
        self._info = info
        self._exchange = exchange
        self._sz_decimals: dict[str, int] = {}
        self._identity_checked = False
        # Before any read or order: an agent address in ACCOUNT_ADDRESS makes every
        # read empty while signed orders execute on the master. Runs once, cached.
        self._ensure_identity()

    def _ensure_identity(self) -> None:
        if not self._identity_checked:
            verify_identity(self._info_client(), self._creds.account_address,
                            self._creds.api_wallet_key)
            self._identity_checked = True

    def _info_client(self):
        if self._info is None:
            self._info = hl.make_info(self._creds.base_url)
        return self._info

    def _exchange_client(self):
        if self._exchange is None:
            self._exchange = hl.make_exchange(self._creds.api_wallet_key,
                                              self._creds.account_address,
                                              self._creds.base_url)
        return self._exchange

    async def sz_decimals(self, symbol: str) -> int:
        if symbol not in self._sz_decimals:
            self._sz_decimals = await asyncio.to_thread(
                hl.sz_decimals_by_symbol, self._info_client())
        return self._sz_decimals[symbol]

    async def best_price(self, symbol: str, side: str) -> Decimal | None:
        """The book's best ask (buy) / bid (sell). A mainnet mark can be 0.1-0.4%
        away from the testnet book, so an IOC priced at the mark never crosses."""
        book = await asyncio.to_thread(hl.l2_book, self._info_client(), symbol)
        return hl.best_price_from_book(book, side)

    async def submit(self, order: VenueOrder) -> VenueAck:
        if self.read_only:
            raise VenueError(f"{self.network} venue is read-only until an operator unlocks it")
        self._ensure_identity()   # cached; the identity check precedes any order
        # Leverage (set once per asset) is account-wide: serialise per symbol so two
        # submissions cannot interleave a leverage change with an order.
        async with hl.symbol_lock(order.symbol):
            if order.leverage is not None and not order.reduce_only:
                current = await asyncio.to_thread(
                    hl.user_leverage, self._info_client(),
                    self._creds.account_address, order.symbol)
                if int(order.leverage) != current:
                    await asyncio.to_thread(
                        hl.update_leverage, self._exchange_client(),
                        int(order.leverage), order.symbol)
            try:
                res = await asyncio.wait_for(
                    asyncio.to_thread(
                        hl.place_order, self._exchange_client(),
                        symbol=order.symbol, is_buy=order.side == "buy", size=order.size,
                        limit_price=order.price, tif=order.tif,
                        trigger_price=order.trigger_price, reduce_only=order.reduce_only,
                        cloid=order.cloid,
                        # The adapter rounds a trigger price with the venue's own rules;
                        # it refuses to send one unrounded, so it needs the symbol's
                        # decimals.
                        sz_decimals=await self.sz_decimals(order.symbol)),
                    timeout=settings.venue_submit_timeout_s)
            except TimeoutError as e:
                raise SubmitTimeout(
                    f"{self.network} submit for cloid {order.cloid} exceeded "
                    f"{settings.venue_submit_timeout_s}s; the order may still reach the "
                    f"venue — recover by cloid, never resubmit") from e
        # The ack timestamp is taken AFTER the venue round trip returns, otherwise
        # the latency histogram measures local work and hides the venue.
        now = datetime.now(tz=UTC)
        if not res["accepted"]:
            return VenueAck(accepted=False, ack_ts=now, reject_reason=res["error"])
        filled = Decimal(res["filled"] or "0")
        return VenueAck(
            accepted=True, ack_ts=now, venue_oid=res["oid"],
            filled_size=filled,
            avg_price=Decimal(res["avg_price"]) if res["avg_price"] else None,
            resting=res["resting"],
            # An aggregate of everything this order filled so far, keyed off the
            # cloid. The executor records it ONLY when the fills feed has no per-fill
            # ids for the cloid yet; the real tids (`fills_by_cloid`) supersede it, so
            # a second partial fill is never lost to this id.
            venue_fill_id=f"{order.cloid}:0" if filled > 0 else None)

    async def cancel(self, cloid: str, symbol: str) -> bool:
        if self.read_only:
            raise VenueError(f"{self.network} venue is read-only until an operator unlocks it")
        try:
            res = await asyncio.wait_for(
                asyncio.to_thread(hl.cancel_by_cloid, self._exchange_client(),
                                  symbol, cloid),
                timeout=settings.venue_submit_timeout_s)
        except TimeoutError as e:
            # Same rule as the submit: a hung cancel is unknown, not failed — the
            # caller keeps the row live rather than claiming a cancel it never saw.
            raise SubmitTimeout(
                f"{self.network} cancel for cloid {cloid} exceeded "
                f"{settings.venue_submit_timeout_s}s; the order may still be live"
            ) from e
        return isinstance(res, dict) and res.get("status") == "ok"

    async def open_orders(self) -> list[dict]:
        return await asyncio.to_thread(hl.open_orders, self._info_client(),
                                       self._creds.account_address)

    async def positions(self) -> list[dict]:
        state = await asyncio.to_thread(hl.user_state, self._info_client(),
                                        self._creds.account_address)
        out = []
        for ap in state.get("assetPositions", []):
            p = ap["position"]
            out.append({"symbol": p["coin"], "size": p["szi"], "entry_price": p.get("entryPx"),
                        "mark_price": p.get("markPx") or p.get("positionValue"),
                        "liquidation_price": p.get("liquidationPx"),
                        "unrealized_pnl": p.get("unrealizedPnl"),
                        "funding_paid": p.get("cumFunding", {}).get("allTime")
                        if isinstance(p.get("cumFunding"), dict) else None})
        return out

    async def account(self) -> dict:
        state = await asyncio.to_thread(hl.user_state, self._info_client(),
                                        self._creds.account_address)
        return {"network": self.network,
                "address": self._creds.account_address,
                "margin_summary": state.get("marginSummary", {}),
                "withdrawable": state.get("withdrawable")}

    async def order_status_by_cloid(self, cloid: str) -> dict | None:
        return await asyncio.to_thread(hl.order_status_by_cloid, self._info_client(),
                                       self._creds.account_address, cloid)

    async def fills_by_cloid(self, cloid: str) -> list[dict]:
        """Every venue fill for this cloid's order. `user_fills` keys fills by oid,
        so the oid comes from orderStatus: no oid = no fills on the venue."""
        parsed = hl.parse_order_status(await self.order_status_by_cloid(cloid))
        oid = parsed["oid"] if parsed else None
        if oid is None:
            return []
        return [f for f in await self.fills() if str(f.get("oid")) == str(oid)]

    async def fills(self) -> list[dict]:
        """The account's fills (`user_fills`, a recent window). Reconciliation diffs
        them against local `filled_size`, so a row the venue never traded shows up."""
        return await asyncio.to_thread(hl.user_fills, self._info_client(),
                                       self._creds.account_address)

    async def aclose(self) -> None:
        return None


# --- factory: active network only ---


def _make_hl_venue(network: str, *, read_only: bool = True) -> HyperliquidVenue:
    """Single seam for tests: patch this to assert a client was never constructed."""
    return HyperliquidVenue(load_credentials(network), read_only=read_only)


def build_venue(network: str, *,
                marks: dict[str, tuple[Decimal, datetime]] | None = None,
                read_only: bool = True) -> Venue:
    """Build a client ONLY for `network`. Mainnet with no key raises here."""
    if network == "paper":
        return PaperVenue(marks)
    if network in ("testnet", "mainnet"):
        return _make_hl_venue(network, read_only=read_only)
    raise VenueError(f"unknown network {network}")


__all__ = [
    "Credentials", "HyperliquidVenue", "PaperVenue", "RoundError", "SubmitTimeout", "Venue",
    "VenueAck", "VenueError", "VenueOrder", "build_venue", "load_credentials",
    "verify_identity",
]
