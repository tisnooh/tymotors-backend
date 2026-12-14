"""Consent-aware marketing recipe for explicit test recipients only.

Production scheduling is intentionally owned by the application integration.
These helpers never enable campaigns or target an existing customer population.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlsplit
from uuid import UUID

from app.services.email_tokens import sign_token
from app.services.email_templates import abandoned_cart_message, newsletter_message


def _identifier(value: str) -> str:
    return str(UUID(value))


def unsubscribe_url(settings, subscriber_id: str) -> str:
    if len(settings.email_token_secret.encode()) < 32:
        raise ValueError("A dedicated email signing secret is required")
    origin = settings.frontend_url.rstrip("/")
    parsed = urlsplit(origin)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("A production-format HTTPS frontend URL is required")
    token = sign_token(settings.email_token_secret,
                       {"purpose": "newsletter_unsubscribe", "subscriber_id": _identifier(subscriber_id)})
    return origin + "/newsletter/unsubscribe?token=" + quote(token, safe="")


class MarketingEmailService:
    """Run actual provider tests only to addresses explicitly authorized by caller."""

    def __init__(self, settings, db, email_service, *, test_recipients: tuple[str, ...]):
        self.settings, self.db, self.email_service = settings, db, email_service
        self.allowed_recipients = frozenset(email_service.normalize_email(v) for v in test_recipients)

    def _recipient(self, recipient: str) -> str:
        normalized = self.email_service.normalize_email(recipient)
        if self.settings.environment != "test" or not self.settings.stripe_test_mode:
            raise ValueError("Marketing recipe requires the test environment")
        if normalized not in self.allowed_recipients:
            raise ValueError("Recipient is not explicitly authorized for tests")
        return normalized

    async def _subscriber(self, recipient: str) -> dict:
        rows = await self.db.select("newsletter_subscribers", params={
            "email": f"eq.{recipient}", "status": "eq.subscribed", "limit": 2})
        if len(rows) != 1:
            raise ValueError("A unique confirmed marketing consent is required")
        row = rows[0]
        if (row.get("status") != "subscribed" or not row.get("confirmed_at")
                or not row.get("consent_at") or row.get("unsubscribed_at")
                or self.email_service.normalize_email(row.get("email") or "") != recipient):
            raise ValueError("Confirmed and active marketing consent is required")
        _identifier(row["id"])
        return row

    async def send_campaign(self, campaign_id: str, recipient: str | None = None) -> dict:
        if recipient is None:
            if not self.allowed_recipients:
                raise ValueError("An explicit test-recipient allowlist is required")
            self._recipient(next(iter(self.allowed_recipients)))
            results = []
            for address in sorted(self.allowed_recipients):
                try:
                    results.append(await self.send_campaign(campaign_id, address))
                except ValueError:
                    results.append({"status": "skipped", "reason": "recipient_or_consent_not_eligible"})
            return {"status": "completed", "sent": sum(r.get("status") == "sent" for r in results),
                    "results": results}
        recipient = self._recipient(recipient)
        campaign_id = _identifier(campaign_id)
        rows = await self.db.select("newsletter_campaigns", params={"id": f"eq.{campaign_id}", "limit": 1})
        if not rows or rows[0].get("status") not in {"draft", "scheduled", "sending", "sent"}:
            raise ValueError("Campaign is unavailable")
        campaign = rows[0]
        if not campaign.get("subject") or not campaign.get("content"):
            raise ValueError("Campaign content is incomplete")
        subscriber = await self._subscriber(recipient)
        content = newsletter_message(campaign["subject"], campaign["content"],
            unsubscribe_url(self.settings, subscriber["id"]),
            preview_text=campaign.get("preview_text") or "", is_test=True)
        # A fresh consent lookup precedes each submission. No customer list is
        # loaded, and the provider is never invoked after an observed opt-out.
        await self._subscriber(recipient)
        return await self.email_service.send(recipient=recipient, email_type="newsletter_campaign",
            content=content, idempotency_key=f"test-campaign:{campaign_id}:{subscriber['id']}",
            user_id=subscriber.get("user_id"),
            metadata={"is_test": True, "campaign_id": campaign_id, "subscriber_id": subscriber["id"]},
            preserve_uncertain_delivery=True)

    async def send_abandoned_cart(self, cart_id: str, recipient: str, *,
                                  minimum_age_hours: int = 24, now: datetime | None = None) -> dict:
        recipient = self._recipient(recipient)
        cart_id = _identifier(cart_id)
        if not 1 <= minimum_age_hours <= 720:
            raise ValueError("Invalid abandoned-cart age")
        current = now or datetime.now(timezone.utc)
        carts = await self.db.select("carts", params={"id": f"eq.{cart_id}", "limit": 1})
        if not carts or not carts[0].get("user_id"):
            raise ValueError("Only an identified test cart can receive reminders")
        cart = carts[0]
        stamp = datetime.fromisoformat(str(cart["updated_at"]).replace("Z", "+00:00"))
        if stamp.tzinfo is None or stamp > current - timedelta(hours=minimum_age_hours):
            raise ValueError("Cart is not abandoned")
        users = await self.db.select("profiles", params={"id": f"eq.{cart['user_id']}", "select": "id,email", "limit": 1})
        if not users or self.email_service.normalize_email(users[0].get("email") or "") != recipient:
            raise ValueError("Cart does not belong to the authorized test recipient")
        if await self.db.select("orders", params={"cart_id": f"eq.{cart_id}", "select": "id", "limit": 1}):
            raise ValueError("Cart already has an order")
        items = await self.db.select("cart_items", params={"cart_id": f"eq.{cart_id}", "order": "id.asc", "limit": 51})
        if not items or len(items) > 50 or any(type(i.get("quantity")) is not int or not 1 <= i["quantity"] <= 20 for i in items):
            raise ValueError("Cart has no valid items")
        for item in items:
            if item.get("updated_at"):
                changed = datetime.fromisoformat(str(item["updated_at"]).replace("Z", "+00:00"))
                if changed.tzinfo is None or changed > current - timedelta(hours=minimum_age_hours):
                    raise ValueError("Cart is not abandoned")
        subscriber = await self._subscriber(recipient)
        content = abandoned_cart_message(items, self.settings.frontend_url.rstrip("/") + "/cart",
                                           unsubscribe_url(self.settings, subscriber["id"]), is_test=True)
        # Re-read revision and consent before handing off to the provider.
        latest = await self.db.select("carts", params={"id": f"eq.{cart_id}", "limit": 1})
        if not latest or latest[0].get("updated_at") != cart["updated_at"]:
            raise ValueError("Cart changed before reminder")
        latest_items = await self.db.select("cart_items", params={"cart_id": f"eq.{cart_id}", "order": "id.asc", "limit": 51})
        if latest_items != items:
            raise ValueError("Cart changed before reminder")
        if await self.db.select("orders", params={"cart_id": f"eq.{cart_id}", "select": "id", "limit": 1}):
            raise ValueError("Cart already has an order")
        await self._subscriber(recipient)
        return await self.email_service.send(recipient=recipient, email_type="abandoned_cart", content=content,
            idempotency_key=f"test-abandoned-cart:{cart_id}:{cart['updated_at']}", user_id=cart["user_id"],
            metadata={"is_test": True, "cart_id": cart_id, "subscriber_id": subscriber["id"]},
            preserve_uncertain_delivery=True)
