"""The persisted order state machine.

Every transition is ONE conditional UPDATE (`WHERE state = ANY(allowed_from)`)
plus an `order_events` insert inside a single transaction, so a crash either
records the move or does not happen. `order_events` is append-only at the DB
level. `cloid` is deterministic from (intent_id, role, attempt); the unique index
`orders_one_live_entry` makes a second live ENTRY order per intent impossible.

`apply_fill` writes the fill AND the resulting position inside the caller's
transaction — the gate must never read a position the fill did not produce.
"""
import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

import asyncpg
from asyncpg.exceptions import UniqueViolationError

from app.config import settings
from app.contracts import OrderState

# B7: the full table, including the terminal paths a venue adapter needs
# (submitted->expired for a submit timeout, ack->cancelled, partial->cancelled/rejected).
# `submitted -> filled/partially_filled` exists because a venue ack can carry the
# fill itself (paper, and Hyperliquid market-IOC): the ack IS the acknowledgement.
# `intent|checked|submitted -> cancelled` is the kill switch cancelling an order that
# is still in flight (reason `kill_switch`): a kill must reach every non-terminal row.
TRANSITIONS: dict[str, set[str]] = {
    "intent": {"checked", "rejected", "cancelled"},
    "checked": {"submitted", "rejected", "cancelled"},
    "submitted": {"acknowledged", "partially_filled", "filled", "rejected", "expired",
                  "cancelled"},
    "acknowledged": {"partially_filled", "filled", "cancelled", "rejected", "expired"},
    "partially_filled": {"filled", "cancelled", "rejected", "expired"},
    "filled": set(),
    "cancelled": set(),
    "rejected": set(),
    "expired": set(),
}

TERMINAL = {"filled", "cancelled", "rejected", "expired"}


class IllegalTransition(RuntimeError):
    """A move the state machine forbids, or a race that another writer won."""


class DuplicateOrder(RuntimeError):
    """A live ENTRY order already exists for this (network, intent_id)."""


def derive_cloid(intent_id: UUID, role: str = "entry", attempt: int = 0) -> str:
    """0x + 32 hex, stable for the same inputs. `attempt` increments only after a
    terminal venue state, so a timeout retry reuses the SAME cloid and the venue
    deduplicates for us."""
    seed = f"{intent_id}:{role}:{attempt}".encode()
    return "0x" + hashlib.sha256(seed).hexdigest()[:32]


async def next_attempt(pool: asyncpg.Pool, intent_id: UUID, role: str,
                       network: str) -> int:
    """The attempt this execution should use for (intent_id, role).

    A previous attempt is only superseded once it reached a TERMINAL state: while
    one is still live the same attempt (and therefore the same cloid) is reused, so
    the unique index and the venue both refuse a second order instead of the
    executor creating one.
    """
    row = await pool.fetchrow(
        """SELECT attempt, state FROM orders
            WHERE intent_id=$1 AND order_role=$2 AND network=$3
            ORDER BY attempt DESC LIMIT 1""", intent_id, role, network)
    if row is None:
        return 0
    return int(row["attempt"]) + 1 if is_terminal(row["state"]) else int(row["attempt"])


def allowed_from(to_state: str) -> list[str]:
    return [f for f, tos in TRANSITIONS.items() if to_state in tos]


@dataclass
class OrderRow:
    id: UUID
    network: str
    intent_id: UUID
    symbol: str
    side: str
    size: Decimal
    state: str
    cloid: str
    order_role: str
    filled_size: Decimal


async def insert_order(conn: asyncpg.Connection, *, intent_id: UUID, run_id: UUID | None,
                       network: str, symbol: str, side: str, order_type: str, tif: str,
                       size: Decimal, price: Decimal | None, leverage: Decimal | None,
                       stop_price: Decimal | None, take_profit: Decimal | None,
                       reduce_only: bool, cloid: str, gate_verdict_id: UUID | None,
                       mark_ts: datetime | None, order_role: str = "entry",
                       parent_order_id: UUID | None = None,
                       attempt: int = 0) -> UUID:
    """Insert the row BEFORE any venue call, so a crash leaves a cloid to recover."""
    try:
        order_id = await conn.fetchval(
            """INSERT INTO orders
               (run_id, intent_id, network, venue, symbol, side, order_type, tif, size,
                price, reduce_only, leverage, stop_price, take_profit, cloid,
                gate_verdict_id, mark_ts, order_role, parent_order_id, attempt, state)
               VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19,$20,
                       'intent')
               RETURNING id""",
            run_id, intent_id, network, settings.venue, symbol, side, order_type, tif, size,
            price, reduce_only, leverage, stop_price, take_profit, cloid,
            gate_verdict_id, mark_ts, order_role, parent_order_id, attempt)
    except UniqueViolationError as e:
        if "orders_one_live_entry" in str(e) or "orders_network_cloid" in str(e):
            raise DuplicateOrder(
                f"live {order_role} order already exists for intent {intent_id} "
                f"on {network} (cloid {cloid})") from e
        raise
    await conn.execute(
        "INSERT INTO order_events (order_id, from_state, to_state, reason, payload) "
        "VALUES ($1, NULL, 'intent', 'created', $2)", order_id,
        _json({"order_type": order_type, "size": str(size),
               "price": str(price) if price is not None else None}))
    return order_id

async def transition(pool: asyncpg.Pool, order_id: UUID, to_state: str, *,
                     reason: str | None = None, payload: dict | None = None,
                     sets: dict | None = None, fill: dict | None = None,
                     fills: list[dict] | None = None) -> asyncpg.Record:
    """Conditional state move + event, one transaction. Raises IllegalTransition if
    the row is not in an allowed source state (including a lost race).

    `fill` — {network, symbol, side, price, size, fee_usd, venue_fill_id} — is
    recorded and the position moved in the SAME transaction (B8): the gate can
    never read an exposure the fill did not produce. `fills` is the same thing for
    a batch recovered from the venue's fills feed (each one idempotent).
    """
    froms = allowed_from(to_state)
    if not froms:
        raise IllegalTransition(f"{to_state} is not a reachable state")
    args: list = [order_id, to_state, froms]
    extra = ""
    for col, val in (sets or {}).items():
        args.append(val)
        extra += f", {col}=${len(args)}"
    async with pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                f"""UPDATE orders o SET state=$2, updated_at=now(){extra}
                      FROM (SELECT id, state FROM orders WHERE id=$1 FOR UPDATE) prev
                     WHERE o.id = prev.id AND prev.state = ANY($3::text[])
                 RETURNING prev.state AS from_state, o.state AS to_state""", *args)
            if row is None:
                cur = await conn.fetchval("SELECT state FROM orders WHERE id=$1", order_id)
                raise IllegalTransition(f"order {order_id}: cannot move {cur} -> {to_state}")
            await conn.execute(
                """INSERT INTO order_events (order_id, from_state, to_state, reason, payload)
                   VALUES ($1,$2,$3,$4,$5)""",
                order_id, row["from_state"], row["to_state"], reason,
                _json(payload) if payload is not None else None)
            if fill is not None:
                await apply_fill(conn, order_id=order_id, **fill)
            for f in fills or ():
                await apply_fill(conn, order_id=order_id, **f)
            return row


def _json(v: object) -> str:
    return json.dumps(v, default=str)


def next_state_for_ack(ack, *, tif: str, size: Decimal) -> tuple[str, str | None]:
    """Map a venue ack to the state machine, including IOC/ALO terminal paths.

    * fully filled            -> filled
    * partially filled        -> partially_filled
    * accepted, no fill, GTC  -> acknowledged (resting)
    * accepted, no fill, IOC  -> expired (an IOC that did not fill is done)
    * accepted, no fill, ALO  -> rejected (post-only that would have crossed)
    """
    filled = getattr(ack, "filled_size", Decimal(0)) or Decimal(0)
    if filled >= size and size > 0:
        return "filled", None
    if filled > 0:
        return "partially_filled", None
    if tif == "Ioc":
        return "expired", "ioc_unfilled"
    if tif == "Alo":
        return "rejected", "alo_would_cross_or_no_fill"
    return "acknowledged", None


async def apply_fill(conn: asyncpg.Connection, *, order_id: UUID, network: str,
                     symbol: str, side: str, price: Decimal, size: Decimal,
                     fee_usd: Decimal, venue_fill_id: str) -> bool:
    """Fill row + order totals + position movement in ONE transaction (caller's).

    Returns False when the fill was already recorded (idempotent replay).
    """
    inserted = await conn.fetchval(
        """INSERT INTO fills (order_id, network, venue_fill_id, price, size, fee_usd)
           VALUES ($1,$2,$3,$4,$5,$6)
           ON CONFLICT (network, venue_fill_id) DO NOTHING
           RETURNING id""",
        order_id, network, venue_fill_id, price, size, fee_usd)
    if inserted is None:
        return False
    await conn.execute(
        """UPDATE orders
              SET filled_size = filled_size + $2,
                  avg_fill_price = ((coalesce(avg_fill_price,0) * filled_size) + ($3 * $2))
                                   / nullif(filled_size + $2, 0),
                  updated_at = now()
            WHERE id = $1""",
        order_id, size, price)
    await _move_position(conn, network=network, symbol=symbol, side=side,
                         price=price, size=size)
    return True


async def _move_position(conn: asyncpg.Connection, *, network: str, symbol: str,
                         side: str, price: Decimal, size: Decimal) -> None:
    row = await conn.fetchrow(
        "SELECT size, entry_price FROM positions WHERE network=$1 AND symbol=$2 FOR UPDATE",
        network, symbol)
    old = Decimal(row["size"]) if row else Decimal(0)
    entry = Decimal(row["entry_price"]) if row and row["entry_price"] is not None else None
    delta = size if side == "buy" else -size
    new = old + delta

    if old == 0 or new == 0:
        new_entry = price
    elif (old > 0) == (delta > 0):
        new_entry = (abs(old) * (entry or price) + abs(delta) * price) / abs(new)
    elif abs(delta) >= abs(old):  # crossed through zero: the position restarts here
        new_entry = price
    else:                          # partial close: entry price unchanged
        new_entry = entry

    unrealized = (price - new_entry) * new if new_entry is not None else Decimal(0)
    await conn.execute(
        """INSERT INTO positions
               (network, symbol, size, entry_price, mark_price, unrealized_pnl, updated_at)
           VALUES ($1,$2,$3,$4,$5,$6,now())
           ON CONFLICT (network, symbol) DO UPDATE SET size=EXCLUDED.size,
             entry_price=EXCLUDED.entry_price, mark_price=EXCLUDED.mark_price,
             unrealized_pnl=EXCLUDED.unrealized_pnl, updated_at=now()""",
        network, symbol, new, new_entry, price, unrealized)


async def open_local_orders(pool: asyncpg.Pool, network: str) -> list[asyncpg.Record]:
    """Orders the local state machine still considers live or in flight."""
    return await pool.fetch(
        """SELECT * FROM orders WHERE network=$1 AND state <> ALL($2::text[])
           ORDER BY created_at""", network, sorted(TERMINAL))


def is_terminal(state: str) -> bool:
    return state in TERMINAL


def now() -> datetime:
    return datetime.now(tz=UTC)


__all__ = [
    "TERMINAL", "TRANSITIONS", "DuplicateOrder", "IllegalTransition", "OrderRow",
    "OrderState", "allowed_from", "apply_fill", "derive_cloid", "insert_order",
    "is_terminal", "next_attempt", "next_state_for_ack", "open_local_orders",
    "transition",
]
