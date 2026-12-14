from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from app.config import Settings

logger = logging.getLogger(__name__)


def should_queue_order_email(settings: Settings, order: dict[str, Any]) -> bool:
    if not settings.email_outbox_enabled or order.get("sales_channel") == "diagnostic":
        return False
    recipient = str(order.get("customer_email") or "").strip().lower()
    if not recipient or order.get("is_test") is not settings.email_test_mode:
        return False
    return not settings.email_test_mode or recipient in settings.email_test_recipients


class OrderEmailOutbox:
    def __init__(
        self,
        settings: Settings,
        db: Any,
        send_order_email: Callable[..., Awaitable[dict[str, Any] | None]],
    ) -> None:
        self.settings = settings
        self.db = db
        self.send_order_email = send_order_email

    async def poll_loop(self) -> None:
        while True:
            try:
                await self.poll_once()
            except Exception:
                logger.error("Order email queue poll failed")
            await asyncio.sleep(30)

    async def poll_once(self, limit: int = 20) -> dict[str, int]:
        counts = {"claimed": 0, "sent": 0, "pending": 0, "blocked": 0}
        if not self.settings.email_outbox_enabled:
            return counts
        if self.settings.email_test_mode and not self.settings.email_test_recipients:
            return counts
        rows = await self.db.rpc("claim_order_email_events", {
            "p_limit": limit,
            "p_test_mode": self.settings.email_test_mode,
            "p_test_recipients": list(self.settings.email_test_recipients),
        })
        for event in rows or []:
            counts["claimed"] += 1
            try:
                state, error = await self._process(event)
            except Exception:
                # The email ledger distinguishes a pre-send failure from uncertainty
                # if a send was already in flight when an exception occurred.
                state, error = "pending", "processing_unavailable"
            finished = await self.db.rpc("finish_order_email_event", {
                "p_event_id": event["id"],
                "p_claim_token": event["claim_token"],
                "p_state": state,
                "p_error_code": error,
            })
            if finished:
                counts[state] += 1
        return counts

    async def _process(self, event: dict[str, Any]) -> tuple[str, str | None]:
        order_id = event["order_id"]
        rows = await self.db.select("orders", params={
            "select": "customer_email,is_test,sales_channel",
            "id": f"eq.{order_id}",
            "limit": 1,
        })
        order = rows[0] if rows else {}
        if not should_queue_order_email(self.settings, order) or (
            order["customer_email"].strip().lower() != event["recipient"]
        ):
            return "blocked", "recipient_changed_or_ineligible"

        log = await self._email_log(event["event_key"])
        if log and log["recipient"] != event["recipient"]:
            return "blocked", "previous_recipient_differs"
        if log and log["status"] == "sent":
            return "sent", None
        if log and not self._can_retry(log):
            return "blocked", "delivery_uncertain"
        result = await self.send_order_email(
            event["kind"],
            order_id,
            amount_cents=event.get("amount_cents"),
            retry_log_id=log["id"] if log else None,
            expected_recipient=event["recipient"],
            expected_is_test=event["is_test"],
        )
        if result and result.get("status") == "sent":
            return "sent", None
        # A concurrent inline send or admin retry may win the email ledger.
        # Re-read it before deciding whether a new attempt is safe.
        latest = await self._email_log(event["event_key"])
        if latest and latest["recipient"] != event["recipient"]:
            return "blocked", "previous_recipient_differs"
        if latest and latest["status"] == "sent":
            return "sent", None
        if latest and not self._can_retry(latest):
            return "blocked", "delivery_uncertain"
        return "pending", "send_not_confirmed"

    async def _email_log(self, event_key: str) -> dict[str, Any] | None:
        rows = await self.db.select("email_logs", params={
            "select": "id,status,recipient,metadata",
            "idempotency_key": f"eq.{event_key}",
            "limit": 1,
        })
        return rows[0] if rows else None

    @staticmethod
    def _can_retry(log: dict[str, Any]) -> bool:
        metadata = log.get("metadata") or {}
        return (log["status"] == "failed"
                and metadata.get("delivery_uncertain") is False
                and metadata.get("retryable") is True)
