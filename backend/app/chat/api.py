"""Chat endpoints.

`POST /api/chat` is SSE and READ-ONLY over desk data: it may call read tools and it
may return a confirm card, but it never executes a write. `POST /api/chat/confirm`
requires the operator header and is the only path that acts on a card. Chat text
never carries the header, so no message can confirm itself.
"""
import json
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.api_c5 import _profile as active_profile
from app.chat import confirm as confirm_mod
from app.chat.engine import run_turn
from app.exec.api import require_operator

router = APIRouter(prefix="/api")


class ChatBody(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    run_id: UUID | None = None
    model_profile: Literal["free", "paid"] | None = None


class ConfirmBody(BaseModel):
    confirm_id: UUID
    edited_args: dict | None = None


def _sse(event: str, data) -> str:
    return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"


def _chunks(text: str, words: int = 6) -> list[str]:
    """Chunk a finished answer so the panel streams without per-token cost."""
    parts = text.split(" ")
    out = []
    for i in range(0, len(parts), words):
        chunk = " ".join(parts[i:i + words])
        out.append(chunk + (" " if i + words < len(parts) else ""))
    return out


@router.post("/chat")
async def chat(request: Request, body: ChatBody) -> StreamingResponse:
    pool = request.app.state.pool
    profile = body.model_profile or active_profile()
    try:
        result = await run_turn(pool, body.message, profile=profile,
                                run_id=body.run_id)
    except Exception as e:  # noqa: BLE001 — the stream still ends with a clean error
        message = f"{type(e).__name__}: {e}"

        async def failed():
            yield _sse("error", {"error": message})
            yield _sse("done", {"error": True, "at": datetime.now(tz=UTC).isoformat()})

        return StreamingResponse(failed(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache"})

    async def gen():
        for tc in result.tool_calls:
            yield _sse("tool", tc)
        if result.confirm:
            yield _sse("confirm_required", result.confirm)
        for chunk in _chunks(result.answer):
            yield _sse("token", {"text": chunk})
        if result.error:
            yield _sse("error", {"error": result.error})
        yield _sse("done", {
            "turn_id": result.turn_id, "answer": result.answer,
            "sources": result.sources, "tool_calls": result.tool_calls,
            "confirm": result.confirm, "refusal": result.refusal,
            "data_missing": result.data_missing,
            "injection_flagged": result.injection_flagged,
            "profile": result.profile,
            "model": result.model,
            "usage": {"tokens_in": result.tokens_in, "tokens_out": result.tokens_out,
                      "cost_usd": round(result.cost_usd, 8),
                      "latency_ms": result.latency_ms},
            "at": datetime.now(tz=UTC).isoformat(),
        })

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no",
                                      "Connection": "keep-alive"})


@router.post("/chat/confirm")
async def chat_confirm(body: ConfirmBody, request: Request,
                       actor: str = Depends(require_operator)) -> dict:
    """Execute one confirm card. Operator header required; single use; 5 min TTL."""
    try:
        return await confirm_mod.execute(request.app.state.pool, body.confirm_id,
                                         body.edited_args, actor=actor)
    except confirm_mod.ConfirmError as e:
        raise HTTPException(409, str(e)) from e


__all__ = ["router"]
