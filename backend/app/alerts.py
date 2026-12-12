"""One alert channel: fill, gate reject, kill engage, pipeline failure.

`ALERT_WEBHOOK_URL` takes a Discord or Slack incoming-webhook URL — both keys are
sent (`content` for Discord, `text` for Slack) so either works unchanged.

**An alert never decides anything.** `notify()` returns False instead of raising on
every failure (no URL, DNS, 500, timeout), so the trade path that raised the alert
has already moved on. There is no retry queue: a dropped alert is logged, not
replayed, because the DB rows are the record of truth.
"""
import logging

import httpx

from app.config import settings

log = logging.getLogger("alerts")
TIMEOUT_S = 5.0


async def notify(kind: str, message: str, **fields: object) -> bool:
    """Post one alert. Never raises."""
    url = settings.alert_webhook_url
    if not url:
        return False
    detail = " ".join(f"{k}={v}" for k, v in fields.items())
    text = f"[{kind}] {message}" + (f" {detail}" if detail else "")
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_S) as client:
            resp = await client.post(url, json={"content": text, "text": text})
            resp.raise_for_status()
        return True
    except Exception:  # noqa: BLE001 — the event already happened; only the alert is lost
        log.warning("alert delivery failed: %s", kind, exc_info=True)
        return False


__all__ = ["notify"]
