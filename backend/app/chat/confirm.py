"""Chat write intents: one single-use confirm card, then the ordinary paths.

`/api/chat` never executes a write. It creates a `chat_confirms` row (TTL 5 min,
bound to action + network + args) and returns `confirm_required` with the exact
summary. `/api/chat/confirm` — operator-authenticated — claims the card with one
conditional UPDATE and then:

* `start_run`     -> the same `enqueue_run` the operator launch button uses;
* `cut_position`  -> a reduce-only `OrderIntent`, gated now, then a normal
                     approval ticket (auto mode executes after the same re-gate);
* `kill_all`      -> `kill.engage` (block only: no venue cancel, no flatten — that
                     stays the operator `--apply` action).

A card is spent even if the dispatch fails (never double-executes), and it cannot
be reused for a different action or after a network switch. A typed "yes" in chat
is text; only this route, with the operator header, can act on a card.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, Decimal
from typing import Any
from uuid import UUID, uuid4

import asyncpg

from app.config import settings
from app.contracts import GateMode, OrderIntent, Side, TimeInForce
from app.risk import approvals, kill
from app.risk.audit import audit
from app.risk.gate import CHECK_NAMES, gate

TTL_S = 300
ACTIONS = ("start_run", "cut_position", "kill_all")
MAX_FRACTION = Decimal("1")


class ConfirmError(Exception):
    """Card unknown/used/expired/network-moved, or the action no longer validates."""


def _dec(value: Any, field: str) -> Decimal:
    try:
        return Decimal(str(value))
    except Exception as e:  # noqa: BLE001 — bad model output is a clean refusal
        raise ConfirmError(f"{field} must be a number") from e


def _symbol(args: dict) -> str:
    symbol = str(args.get("symbol") or "").upper()
    if symbol not in settings.symbols:
        raise ConfirmError(f"symbol must be one of {', '.join(settings.symbols)}")
    return symbol


def _profile(args: dict) -> str:
    profile = str(args.get("model_profile") or "free")
    if profile not in ("free", "paid"):
        raise ConfirmError("model_profile must be free or paid")
    return profile


async def _cut_terms(pool: asyncpg.Pool, args: dict, network: str) -> dict:
    symbol = _symbol(args)
    fraction = _dec(args.get("fraction"), "fraction")
    if not (Decimal(0) < fraction <= MAX_FRACTION):
        raise ConfirmError("fraction must be greater than 0 and at most 1 "
                           "(1 = close the whole position)")
    row = await pool.fetchrow(
        """SELECT size, mark_price, entry_price FROM positions
            WHERE network=$1 AND symbol=$2""", network, symbol)
    if row is None or Decimal(row["size"]) == 0:
        raise ConfirmError(f"no open {symbol} position on {network}")
    size = Decimal(row["size"])
    price = row["mark_price"] or row["entry_price"]
    if price is None:
        price = await pool.fetchval(
            """SELECT mark_price FROM mark_prices WHERE venue=$1 AND symbol=$2
                ORDER BY ts DESC LIMIT 1""", settings.venue, symbol)
    if price is None:
        raise ConfirmError(f"no stored mark price for {symbol}; cannot size the cut")
    price = Decimal(price)
    # Round the notional UP to the cent. Rounded down, the executor's
    # floor(notional / price) comes out one lot smaller than the position — exactly
    # how the live 0.0001 ETH dust was created — and a close-all 0.0161 became 0.0160.
    notional = (abs(size) * price * fraction).quantize(Decimal("0.01"),
                                                       rounding=ROUND_CEILING)
    return {"symbol": symbol, "fraction": fraction, "position_size": size,
            "side": Side.SELL.value if size > 0 else Side.BUY.value,
            "price": price, "notional_usd": notional}


async def summary(pool: asyncpg.Pool, action: str, args: dict, *,
                  network: str) -> dict:
    """The card's exact contents. Also the validation gate for create and execute."""
    if action not in ACTIONS:
        raise ConfirmError(f"unknown chat action {action!r}")
    base = {"action": action, "network": network,
            "gate_checks": list(CHECK_NAMES), "ttl_seconds": TTL_S}
    if action == "start_run":
        return {**base, "symbol": _symbol(args), "model_profile": _profile(args),
                "effects": "Queues one pipeline run. Any intent it produces still "
                           "passes the deterministic gate and needs an approval ticket."}
    if action == "kill_all":
        return {**base,
                "effects": "Blocks every new order on this network immediately, cancels "
                           "the open orders on paper/testnet (mainnet only inside an "
                           "operator unlock), and is audited. Positions are not "
                           "flattened (that is the operator kill with --flatten). "
                           "Re-arming is operator-only."}
    terms = await _cut_terms(pool, args, network)
    return {**base, "symbol": terms["symbol"], "fraction": str(terms["fraction"]),
            "position_size": str(terms["position_size"]), "side": terms["side"],
            "reduce_only": True,
            "notional_estimate_usd": str(terms["notional_usd"]),
            "effects": "Creates a reduce-only market intent, gates it now, and opens a "
                       "pending approval ticket. No order is submitted until the gate "
                       "passes and you approve the ticket."}


async def create(pool: asyncpg.Pool, action: str, args: dict, *,
                 network: str, requested_by: str = "chat") -> dict:
    """Validate and persist a confirm card. Read-only until a confirm arrives."""
    card = await summary(pool, action, args, network=network)  # raises ConfirmError
    expires_at = datetime.now(tz=UTC) + timedelta(seconds=TTL_S)
    row = await pool.fetchrow(
        """INSERT INTO chat_confirms (expires_at, network, action, args, summary,
                                      requested_by)
           VALUES ($1,$2,$3,$4::jsonb,$5::jsonb,$6)
           RETURNING confirm_id, expires_at""",
        expires_at, network, action, json.dumps(args, default=str),
        json.dumps(card, default=str), requested_by)
    return {"confirm_id": str(row["confirm_id"]), "action": action,
            "summary": card, "expires_at": row["expires_at"].isoformat()}


async def _cut(pool: asyncpg.Pool, args: dict, *, actor: str) -> dict:
    """Reduce-only intent -> gate -> approval ticket (auto mode: execute after pass)."""
    network = settings.network
    terms = await _cut_terms(pool, args, network)
    now = datetime.now(tz=UTC).replace(microsecond=0)
    intent = OrderIntent(
        intent_id=uuid4(), run_id=uuid4(), as_of=now, symbol=terms["symbol"],
        side=Side(terms["side"]), notional_usd=terms["notional_usd"],
        order_type="market", leverage=Decimal(1),
        stop_loss=terms["price"], reduce_only=True,
        time_in_force=TimeInForce.IOC,
        thesis=f"operator confirmed a {terms['fraction']} cut of the "
               f"{terms['symbol']} position in chat",
        invalidation="operator cancels the ticket before approval")
    # The executor needs an authoritative intent artifact + run + PM decision.
    # finished_at stays NULL so the decision never enters scored PM memory.
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                """INSERT INTO runs (id, as_of, symbol, network, model_profile, status)
                   VALUES ($1,$2,$3,$4,'chat','completed')""",
                intent.run_id, now, intent.symbol, network)
            await conn.execute(
                """INSERT INTO agent_outputs (run_id, role, stage, model, content)
                   VALUES ($1,'chat','intent','chat',$2::jsonb)""",
                intent.run_id, json.dumps(intent.model_dump(), default=str))
            await conn.execute(
                """INSERT INTO decisions (run_id, intent_id, approved, action,
                                          final_notional, reasons)
                   VALUES ($1,$2,true,'approve',$3,$4::jsonb)""",
                intent.run_id, intent.intent_id, intent.notional_usd,
                json.dumps(["chat confirm card: operator-confirmed reduce-only cut"]))
    verdict = await gate(pool, intent, actor=actor, actor_type="chat")
    if verdict.verdict != "pass":
        return {"intent_id": str(intent.intent_id), "verdict": "reject",
                "reasons": verdict.reasons, "ticket": None,
                "note": "gate rejected the cut; no ticket opened"}
    if verdict.mode == GateMode.AUTO:
        from app.exec.runner import execute_after_pass

        result = await execute_after_pass(pool, intent)
        return {"intent_id": str(intent.intent_id), "verdict": "pass",
                "ticket": "auto", "execution": result.status}
    await approvals.create_pending(pool, verdict)
    return {"intent_id": str(intent.intent_id), "verdict": "pass",
            "ticket": "pending",
            "note": "pending approval ticket; no order until it is approved"}


async def execute(pool: asyncpg.Pool, confirm_id: UUID, edited_args: dict | None, *,
                  actor: str) -> dict:
    """Claim the card once, revalidate, then run the ordinary path."""
    row = await pool.fetchrow(
        """UPDATE chat_confirms SET used_at=now(), used_by=$2
            WHERE confirm_id=$1 AND used_at IS NULL AND expires_at > now()
        RETURNING confirm_id, network, action, args, summary""", confirm_id, actor)
    if row is None:
        raise ConfirmError("confirm card is unknown, already used, or expired")
    network = settings.network
    action = row["action"]
    stored = row["args"] if isinstance(row["args"], dict) else json.loads(row["args"])
    args = {**stored, **(edited_args or {})}
    if row["network"] != network:
        await audit(pool, actor=actor, actor_type="chat", action="chat_confirm_refused",
                    network=network,
                    payload={"confirm_id": str(confirm_id), "action": action,
                             "reason": f"card bound to {row['network']}, active is {network}"})
        raise ConfirmError(f"card was created for {row['network']}; the active network is "
                           f"{network}. Ask again on this network.")
    try:
        card = await summary(pool, action, args, network=network)
        if action == "start_run":
            from app.api_c5 import enqueue_run

            result = await enqueue_run(pool, symbol=card["symbol"],
                                       profile=card["model_profile"],
                                       as_of=datetime.now(tz=UTC).replace(microsecond=0))
        elif action == "kill_all":
            # A kill from chat must also take the orders off the book: paper/testnet
            # directly, mainnet only inside a live operator unlock window (a venue
            # cancel is a write). Positions are never flattened here.
            cancel = network in ("paper", "testnet")
            if network == "mainnet":
                from app.risk.unlock import is_unlocked

                cancel = await is_unlocked(pool, network)
            report = await kill.engage(pool, network, actor=actor, actor_type="chat",
                                       reason=f"chat confirm {confirm_id}", flatten=False,
                                       cancel_apply=cancel)
            result = {"kill_switch": await kill.state(pool, network)}
            if report is not None:
                result["cancel_pass"] = report
        else:
            result = await _cut(pool, args, actor=actor)
    except ConfirmError:
        raise
    except Exception as e:  # noqa: BLE001 — the card is spent; report, never retry
        await pool.execute(
            "UPDATE chat_confirms SET result=$2::jsonb WHERE confirm_id=$1",
            confirm_id, json.dumps({"error": f"{type(e).__name__}: {e}"}))
        raise ConfirmError(f"action failed after the card was spent: "
                           f"{type(e).__name__}: {e}") from e
    await pool.execute("UPDATE chat_confirms SET result=$2::jsonb WHERE confirm_id=$1",
                       confirm_id, json.dumps(result, default=str))
    await audit(pool, actor=actor, actor_type="chat", action="chat_confirm",
                network=network,
                payload={"confirm_id": str(confirm_id), "action": action,
                         "args": args, "summary": card, "result": result})
    return {"confirm_id": str(confirm_id), "action": action, "status": "executed",
            "summary": card, "result": result}


__all__ = ["ACTIONS", "ConfirmError", "TTL_S", "create", "execute", "summary"]
