"""Administrator-only email recipes and consent-aware test operations."""
from __future__ import annotations

from dataclasses import replace
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, EmailStr, Field

from app.services.email_templates import (welcome, password_recovery, account_confirmation,
    order_event, support_receipt, support_operator_notification, support_reply,
    newsletter_message, abandoned_cart_message, invoice_available)
from app.services.marketing_emails import MarketingEmailService, unsubscribe_url
from app.services.support_emails import allowed, notify_support, send_support_reply
from app.supabase_rest import SupabaseError


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RecipeInput(Input):
    run_id: UUID
    recipient: EmailStr
    kind: Literal["welcome", "account_confirmation", "password_reset", "order_confirmation", "payment_confirmed",
                  "order_processing", "order_shipped", "order_delivered", "order_cancelled", "refund_confirmed",
                  "withdrawal_received", "support_received", "support_operator", "support_reply",
                  "newsletter_campaign", "abandoned_cart", "invoice_available"]


class ReplyInput(Input):
    reply_id: UUID
    message: str = Field(min_length=1, max_length=10000)


class CampaignInput(Input):
    subject: str = Field(min_length=1, max_length=200)
    content: str = Field(min_length=1, max_length=20000)
    preview_text: str = Field(default="", max_length=200)


class RecipientInput(Input):
    recipient: EmailStr


def create_email_operations_router(config, db, email_service, require_admin):
    router = APIRouter(prefix="/admin", dependencies=[Depends(require_admin)])

    @router.get("/email-operations")
    async def status():
        s = config()
        return {"test_mode": s.email_test_mode, "test_recipients": list(s.email_test_recipients),
                "outbox_enabled": s.email_outbox_enabled, "jobs_configured": bool(s.email_jobs_secret),
                "provider": s.email_provider, "from": s.email_from_address, "reply_to": s.email_reply_to}

    @router.post("/email-tests", status_code=202)
    async def recipe(payload: RecipeInput):
        s = config()
        recipient = email_service.normalize_email(str(payload.recipient))
        if recipient not in {email_service.normalize_email(v) for v in s.email_test_recipients}:
            raise HTTPException(409, "An explicitly authorized test inbox is required")
        base = s.frontend_url.rstrip("/")
        order = {"order_number": "SPECIMEN-" + str(payload.run_id)[:8], "total_cents": 31400,
                 "subtotal_cents": 29900, "shipping_amount_cents": 1500, "tax_amount_cents": 0,
                 "currency": "EUR", "carrier": "Transporteur fictif", "tracking_number": "TEST-NO-SHIPMENT",
                 "tracking_url": base + "/support/track", "is_test": True}
        items = [{"product_name": "Article de recette — aucune commande", "quantity": 1, "unit_amount_cents": 29900}]
        # Intentionally invalid auth token: these render tests never issue or consume credentials.
        confirm = base + "/auth/confirm?type=email&token_hash=SPECIMEN-INVALID"
        kind = payload.kind
        if kind == "welcome": content = welcome("Test", base + "/account")
        elif kind == "account_confirmation": content = account_confirmation(confirm)
        elif kind == "password_reset": content = password_recovery(base + "/auth/confirm?type=recovery&token_hash=SPECIMEN-INVALID")
        elif kind.startswith("order_") or kind in {"payment_confirmed", "refund_confirmed"}:
            content = order_event(kind, order, items, base + "/support/track", amount_cents=31400 if kind == "refund_confirmed" else None)
        elif kind in {"support_received", "withdrawal_received"}:
            content = support_receipt(order["order_number"], "Demande fictive", base + "/support/contact")
        elif kind == "support_operator":
            content = support_operator_notification(order["order_number"], "Test", recipient, "SAV fictif", "Message de recette", base + "/admin")
        elif kind == "support_reply":
            content = support_reply(order["order_number"], "SAV fictif", "Réponse de recette", base + "/support/contact")
        elif kind == "invoice_available":
            content = invoice_available(order["order_number"], base + "/email-test/specimen", is_test=True)
        else:
            subscribers = await db.select("newsletter_subscribers", params={"email": f"eq.{recipient}", "limit": 1})
            if not subscribers or subscribers[0].get("status") != "subscribed" or not subscribers[0].get("confirmed_at") or not subscribers[0].get("consent_at") or subscribers[0].get("unsubscribed_at"):
                raise HTTPException(409, "A confirmed test marketing consent is required")
            unsubscribe = unsubscribe_url(s, subscribers[0]["id"])
            content = (newsletter_message("Recette newsletter TYMotors", "Message fictif, aucune vente.", unsubscribe, is_test=True)
                       if kind == "newsletter_campaign" else abandoned_cart_message(items, base + "/cart", unsubscribe, is_test=True))
        from app.services.email_templates import EmailContent
        content = EmailContent("[TEST " + str(payload.run_id)[:8] + "] " + content.subject, content.html, content.text, content.attachments)
        return await email_service.send(recipient=recipient, email_type=kind, content=content,
            idempotency_key=f"email-recipe:{payload.run_id}:{kind}:{recipient}",
            metadata={"is_test": True, "recipe_run_id": str(payload.run_id), "render_only": True},
            preserve_uncertain_delivery=True)

    @router.post("/contact-messages/{request_id}/notify", status_code=202)
    async def notify(request_id: UUID):
        return await notify_support(config(), db, email_service, str(request_id))

    @router.post("/contact-messages/{request_id}/reply", status_code=202)
    async def reply(request_id: UUID, payload: ReplyInput, admin=Depends(require_admin)):
        rows = await db.select("contact_messages", params={"id": f"eq.{request_id}", "limit": 1})
        if not rows or not allowed(config(), email_service, rows[0]["email"]):
            raise HTTPException(409, "Support recipient unavailable in this mode")
        data = {"id": str(payload.reply_id), "contact_message_id": str(request_id),
                "actor_id": admin["id"], "message": payload.message}
        try:
            await db.insert("support_email_replies", data)
        except SupabaseError as error:
            if error.status_code != 409: raise
            existing = await db.select("support_email_replies", params={"id": f"eq.{payload.reply_id}", "limit": 1})
            if not existing or any(existing[0].get(key) != value for key, value in data.items()):
                raise HTTPException(409, "Reply identifier already belongs to another request")
        return await send_support_reply(config(), db, email_service, str(payload.reply_id))

    @router.post("/newsletter/campaigns", status_code=201)
    async def campaign(payload: CampaignInput):
        rows = await db.insert("newsletter_campaigns", {**payload.model_dump(), "status": "draft"})
        return rows[0]

    @router.post("/newsletter/campaigns/{campaign_id}/test", status_code=202)
    async def campaign_test(campaign_id: UUID, payload: RecipientInput):
        s = config()
        service = MarketingEmailService(replace(s, environment="test", stripe_mode="test"), db, email_service,
                                        test_recipients=s.email_test_recipients)
        try: return await service.send_campaign(str(campaign_id), str(payload.recipient))
        except ValueError as error: raise HTTPException(409, str(error)) from None

    @router.post("/carts/{cart_id}/email-test", status_code=202)
    async def cart_test(cart_id: UUID, payload: RecipientInput):
        s = config()
        service = MarketingEmailService(replace(s, environment="test", stripe_mode="test"), db, email_service,
                                        test_recipients=s.email_test_recipients)
        try: return await service.send_abandoned_cart(str(cart_id), str(payload.recipient))
        except ValueError as error: raise HTTPException(409, str(error)) from None

    return router
