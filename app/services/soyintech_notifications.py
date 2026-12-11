"""Notify the fixed supplier after a verified paid order; never place or pay an order."""
from __future__ import annotations

import hashlib
from datetime import datetime
from html import escape
import logging

from fastapi import HTTPException

from app.soyintech_direct import prepare_direct_draft
from app.services.email_templates import EmailAttachment, EmailContent, _layout
from app.services.soyintech_csv import expected_order_token, export_supplier_csv

logger = logging.getLogger("tymotors.soyintech_notifications")
RECIPIENT = "nicy@soyintech.cn"
EMAIL_TYPE = "supplier_paid_notification"


def notification_content(preview: dict) -> EmailContent:
    snapshot = preview["snapshot"]
    address = snapshot["shipping_address"]
    text = "\n".join([
        "Hello Nicy,",
        f"A customer payment has been confirmed for TYMotors order {snapshot.get('order_number') or snapshot['order_id']}.",
        "This is a paid-customer-order notification and a request for your written confirmation, not a supplier purchase order or payment authorization.",
        "Do not purchase, manufacture or dispatch anything until TYMotors explicitly approves your current complete quote.",
        "Items:",
        *[f"- {line['quantity']} pair(s), TYMotors SKU {line['sku']}, Soyintech reference {line['supplier_reference']}; BMW F30 saloon 2013–2018 only, not F32." for line in snapshot["lines"]],
        "Delivery recipient:", snapshot["customer_name"], address["line1"], address.get("line2") or "",
        f"{address['postal_code']} {address['city']}", address.get("state") or "", address["country"],
        f"Telephone: {snapshot['customer_phone']}",
        "Please confirm exact variant, availability, product and France delivery costs, currency, taxes/duties and delivery time.",
        "Please provide QC photos of the exact pair before dispatch and neutral packaging: no supplier advertising or supplier-priced sales invoice inside the parcel; retain all legally required customs and transport documents.",
        "Please confirm handling of defects, wrong items and returns. Following separate manual approval and dispatch, reply with carrier and tracking number using this TYMotors order reference.",
        "Prior sample quotations are not an approved price for this order. TYMotors has not authorized any supplier charge through this notification.",
    ])
    subject = f"TYMotors — paid customer order notification — {snapshot.get('order_number') or snapshot['order_id']}"
    html, plain = _layout("Supplier confirmation requested", '<p style="white-space:pre-wrap;color:#d5d8df">' + escape(text) + "</p>", text)
    return EmailContent(subject, html, plain)


class SoyintechNotifications:
    def __init__(self, settings, db, email_service):
        self.settings, self.db, self.email_service = settings, db, email_service

    @property
    def recipient(self) -> str:
        return "caro@soyintech.cn" if self.settings.soyintech_csv_exchange_enabled else RECIPIENT

    def _content(self, preview: dict) -> EmailContent:
        content = notification_content(preview)
        if not self.settings.soyintech_csv_exchange_enabled:
            return content
        data = export_supplier_csv(preview, self.settings.soyintech_csv_signing_secret)
        instructions = ("\nPlease complete the attached UTF-8 CSV using accepted, unavailable or shipped; "
                        "preserve the original columns and order_token. Return the file to contact@tymotors.fr. "
                        "Prices are full-row amounts with a decimal point and currency USD or EUR; dates YYYY-MM-DD. "
                        "The file is not a purchase, payment or dispatch authorization.")
        text = content.text.replace("Hello Nicy,", "Hello Caro,") + instructions
        html, plain = _layout("Supplier confirmation requested", '<p style="white-space:pre-wrap;color:#d5d8df">' + escape(text) + "</p>", text)
        return EmailContent(content.subject, html, plain, (EmailAttachment("tymotors-order.csv", data),))

    @staticmethod
    def _fingerprint(content: EmailContent) -> str:
        # Preserve the existing fingerprint for historical plain-text notifications.
        digest = hashlib.sha256(content.text.encode())
        for attachment in content.attachments:
            digest.update(b"\0" + attachment.name.encode() + b"\0" + attachment.content)
        return digest.hexdigest()

    async def _load(self, order_id: str):
        orders = await self.db.select("orders", params={"id": f"eq.{order_id}", "limit": 1,
            "select": "id,order_number,updated_at,status,payment_status,is_test,sales_channel,fulfillment_status,requires_compatibility_review,customer_name,customer_phone,shipping_address,stripe_session_id,stripe_payment_intent_id"})
        if not orders:
            raise HTTPException(404, "Commande introuvable")
        order = orders[0]
        shipping_address = order.get("shipping_address")
        shipping_address = shipping_address if isinstance(shipping_address, dict) else {}
        # Automatic transmission never substitutes a billing name for the recipient.
        recipient_name = shipping_address.get("recipient_name")
        order = {**order, "customer_name": recipient_name,
                 "customer_phone": shipping_address.get("recipient_phone") or order.get("customer_phone")}
        items = await self.db.select("order_items", params={"order_id": f"eq.{order_id}", "order": "id.asc", "limit": 21,
            "select": "id,product_id,product_name,sku,quantity,selected_vehicle,compatibility_result"})
        suppliers = await self.db.select("supplier_orders", params={"order_id": f"eq.{order_id}", "limit": 2,
            "select": "id,status,updated_at,alibaba_order_id,agent_order_id"})
        supplier = suppliers[0] if len(suppliers) == 1 else None
        sources = await self.db.select("supplier_order_items", params={"supplier_order_id": f"eq.{supplier['id']}", "limit": 21,
            "select": "order_item_id,supplier_order_id,product_id,sku,quantity,supplier_name,supplier_reference"}) if supplier else []
        preview = prepare_direct_draft(order, items, supplier, sources)
        blockers = [b for b in preview["blockers"] if b["code"] != "supplier_approval_required"]
        if not isinstance(recipient_name, str) or not recipient_name.strip():
            blockers.append({"code": "shipping_recipient_not_confirmed"})
        # A paid order starts at pending_validation. Notification is not approval.
        if supplier and supplier.get("status") not in {"pending_validation", "approved"}:
            blockers.append({"code": "supplier_workflow_not_eligible"})
        if not self.settings.soyintech_paid_notifications_enabled:
            blockers.append({"code": "notifications_disabled"})
        if self.settings.soyintech_csv_exchange_enabled and len(self.settings.soyintech_csv_signing_secret.encode()) < 32:
            blockers.append({"code": "csv_signing_not_configured"})
        if self.settings.environment != "production" or self.settings.stripe_test_mode:
            blockers.append({"code": "live_production_required"})
        if (not self.settings.email_enabled or self.settings.email_provider != "brevo"
                or not self.settings.brevo_api_key
                or self.settings.email_from_address.casefold() != "contact@tymotors.fr"
                or self.settings.email_reply_to.casefold() != "contact@tymotors.fr"):
            blockers.append({"code": "professional_email_not_configured"})
        if (not str(order.get("stripe_session_id") or "").startswith("cs_live_")
                or not str(order.get("stripe_payment_intent_id") or "").startswith("pi_")):
            blockers.append({"code": "verified_live_payment_required"})
        return preview, blockers

    async def _log(self, order_id: str):
        rows = await self.db.select("email_logs", params={"idempotency_key": f"eq.soyintech:paid:{order_id}", "limit": 1,
            "select": "id,order_id,recipient,email_type,status,created_at,updated_at,sent_at,metadata"})
        return rows[0] if rows else None

    async def status(self, order_id: str) -> dict:
        preview, blockers = await self._load(order_id)
        log = await self._log(order_id)
        delivery = None
        if log:
            metadata = log.get("metadata") or {}
            fingerprint = self._fingerprint(self._content(preview)) if not blockers else None
            same_content = fingerprint == metadata.get("content_fingerprint")
            if log.get("status") == "failed" and metadata.get("delivery_uncertain") is True:
                blockers.append({"code": "delivery_outcome_uncertain"})
            if log.get("status") == "failed" and not same_content and not blockers:
                blockers.append({"code": "notification_snapshot_changed"})
            can_retry = (not blockers and log.get("status") == "failed" and metadata.get("retryable") is True
                         and metadata.get("delivery_uncertain") is False and same_content
                         and log.get("recipient") == self.recipient and log.get("email_type") == EMAIL_TYPE)
            delivery = {key: log.get(key) for key in ("id", "status", "created_at", "updated_at", "sent_at")}
            delivery.update(can_retry=can_retry, error_message=("Résultat d’envoi incertain : vérifier auprès du prestataire avant toute relance."
                if metadata.get("delivery_uncertain") else "Le prestataire a refusé la notification." if log.get("status") == "failed" else None))
        status = (log.get("status") if log else "not_enabled" if not self.settings.soyintech_paid_notifications_enabled
                  else "not_eligible" if blockers else "not_sent")
        return {"provider": "Soyintech", "recipient": self.recipient,
                "exchange_mode": "csv" if self.settings.soyintech_csv_exchange_enabled else "email",
                "inbox_enabled": self.settings.soyintech_csv_inbox_enabled,
                "enabled": self.settings.soyintech_paid_notifications_enabled,
                "route_validated": not any(b["code"] in {"supplier_dossier_missing", "supplier_snapshot_mismatch", "supplier_not_soyintech",
                    "supplier_reference_not_confirmed", "unsupported_sku", "pilot_fitment_not_confirmed", "destination_not_verified",
                    "invalid_order_lines", "invalid_order_line", "shipping_address_incomplete", "shipping_recipient_not_confirmed",
                    "shipping_phone_required"} for b in blockers),
                "status": status, "blockers": blockers, "delivery": delivery, "automatic_purchase": False}

    async def notify_paid_order(self, order_id: str) -> dict:
        """Called only after signed webhook validation and complete_paid_order succeeded."""
        try:
            if not self.settings.soyintech_paid_notifications_enabled:
                return {"status": "not_enabled", "sent": False}
            preview, blockers = await self._load(order_id)
            if blockers:
                return {"status": "not_eligible", "sent": False}
            content = self._content(preview)
            exchange_metadata = ({"exchange_mode": "csv", "order_token_sha256": hashlib.sha256(
                expected_order_token(preview, self.settings.soyintech_csv_signing_secret).encode()).hexdigest()}
                if self.settings.soyintech_csv_exchange_enabled else {"exchange_mode": "email"})
            return await self.email_service.send(recipient=self.recipient, email_type=EMAIL_TYPE, content=content,
                idempotency_key=f"soyintech:paid:{order_id}", order_id=order_id,
                metadata={"provider": "Soyintech", "notification_kind": "paid_order_confirmation_request",
                          **exchange_metadata, "content_fingerprint": self._fingerprint(content),
                          "retryable": False, "delivery_uncertain": False}, preserve_uncertain_delivery=True)
        except Exception:
            # A supplier email failure must never revert or fail a confirmed payment.
            logger.error("Supplier paid-order notification could not be completed")
            return {"status": "failed", "sent": False}

    async def retry(self, order_id: str, expected_log_updated_at: str) -> dict:
        state = await self.status(order_id)
        log = await self._log(order_id)
        try:
            same_version = bool(log) and datetime.fromisoformat(str(log.get("updated_at")).replace("Z", "+00:00")) == datetime.fromisoformat(expected_log_updated_at.replace("Z", "+00:00"))
        except ValueError:
            same_version = False
        if not same_version or not (state.get("delivery") or {}).get("can_retry"):
            raise HTTPException(409, "Cette notification ne peut pas être relancée. Actualisez son état.")
        preview, blockers = await self._load(order_id)
        content = self._content(preview)
        if blockers or self._fingerprint(content) != (log.get("metadata") or {}).get("content_fingerprint"):
            raise HTTPException(409, "Le dossier a changé. Vérification manuelle nécessaire.")
        metadata = {**log["metadata"], "retryable": False, "delivery_uncertain": False}
        result = await self.email_service.retry_failed(log["id"], self.recipient, content,
            expected_updated_at=log["updated_at"], metadata=metadata)
        if result["status"] == "not_retryable":
            raise HTTPException(409, "La notification est déjà prise en charge.")
        return {"accepted": True, "delivery": result["status"]}
