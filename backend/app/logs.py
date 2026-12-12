"""Structured logs: one JSON line per record, carrying the run/order/network context.

The context travels in `contextvars`, so a log call deep inside the executor or a
pipeline stage carries its ids without threading parameters through every function.
`bind()` is called at the entry points that know them (executor, pipeline, API); the
message itself is unchanged, the ids land beside it.

Nothing here logs a secret: only ids and the message the caller wrote.
"""
import contextvars
import json
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime

CTX: dict[str, contextvars.ContextVar] = {
    "run_id": contextvars.ContextVar("run_id", default=None),
    "order_id": contextvars.ContextVar("order_id", default=None),
    "network": contextvars.ContextVar("network", default=None),
}


class JsonFormatter(logging.Formatter):
    """`{"ts","level","logger","message"}` plus whatever context is bound."""

    def format(self, record: logging.LogRecord) -> str:
        out = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key, var in CTX.items():
            value = var.get()
            if value is not None:
                out[key] = str(value)
        if record.exc_info:
            out["exc"] = self.formatException(record.exc_info)
        return json.dumps(out, default=str)


def bind(**kw: object) -> None:
    """Attach ids to every log line emitted later in this task (asyncio copies the
    context per task, so one request's ids never leak into another's)."""
    for key, value in kw.items():
        if key not in CTX:
            raise KeyError(f"unknown log context key {key!r}")
        CTX[key].set(value)


@contextmanager
def bind_ctx(**kw: object) -> Iterator[None]:
    """Scoped `bind`: the context is restored when the block exits."""
    tokens = [(key, CTX[key].set(value)) for key, value in kw.items()]
    try:
        yield
    finally:
        for key, token in tokens:
            CTX[key].reset(token)


def setup(level: int = logging.INFO) -> None:
    """Install the JSON formatter on the root logger once per process."""
    root = logging.getLogger()
    if any(getattr(h, "_desk_json", False) for h in root.handlers):
        return
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    handler._desk_json = True  # type: ignore[attr-defined]
    root.handlers[:] = [handler]
    root.setLevel(level)


__all__ = ["CTX", "JsonFormatter", "bind", "bind_ctx", "setup"]
