"""Validate signed supplier replies before a single transactional import."""
from __future__ import annotations

import hashlib

from app.services.soyintech_csv import parse_supplier_csv, verify_returned_row
from app.services.soyintech_notifications import SoyintechNotifications

ALLOWED_SENDERS = frozenset({"nicy@soyintech.cn", "caro@soyintech.cn"})


class SoyintechCsvImporter:
    """Quotes never alter sale prices; only an already-approved shipment advances."""

    def __init__(self, settings, db, email_service):
        self.settings, self.db, self.email_service = settings, db, email_service

    async def import_attachment(self, content: bytes, sender: str, source_id: str) -> dict:
        if sender.casefold() not in ALLOWED_SENDERS:
            raise ValueError("Supplier sender is not permitted")
        if (not self.settings.soyintech_csv_exchange_enabled or self.settings.environment != "production"
                or self.settings.stripe_test_mode or len(self.settings.soyintech_csv_signing_secret) < 32):
            raise ValueError("Supplier CSV exchange is not configured")
        rows = parse_supplier_csv(content)
        if not rows:
            raise ValueError("Supplier CSV reply is empty")
        # Pilot scope is one item / one order, so partial multi-item shipments
        # cannot accidentally be interpreted as a complete fulfillment.
        if len(rows) != 1:
            raise ValueError("Multiple supplier items require an atomic batch importer")
        reference = rows[0].order_reference
        orders = await self.db.select("orders", params={"order_number": f"eq.{reference}", "select": "id,fulfillment_status,status,tracking_number,carrier,tracking_url", "limit": 2})
        if len(orders) != 1:
            raise ValueError("Supplier order reference is not unique")
        digest = hashlib.sha256(content).hexdigest()
        preview, blockers = await SoyintechNotifications(self.settings, self.db, self.email_service)._load(orders[0]["id"])
        ignored = {"supplier_approval_required", "supplier_workflow_not_eligible"}
        if (orders[0].get("fulfillment_status") == "shipped" and orders[0].get("status") not in {"cancelled", "refunded", "payment_failed"}
                and rows[0].supplier_status == "shipped" and orders[0].get("tracking_number") == rows[0].tracking_number
                and orders[0].get("carrier") == rows[0].carrier
                and (orders[0].get("tracking_url") or "") == rows[0].tracking_url):
            ignored.add("order_not_dispatchable")
        if any(blocker["code"] not in ignored for blocker in blockers):
            raise ValueError("Supplier order is not eligible")
        if len(preview["snapshot"]["lines"]) != 1:
            raise ValueError("Multiple supplier items require an atomic batch importer")
        if not verify_returned_row(rows[0], preview, self.settings.soyintech_csv_signing_secret):
            raise ValueError("Supplier reply does not match the signed order")
        row, snapshot = rows[0], preview["snapshot"]
        result = await self.db.rpc("import_soyintech_csv_reply", {
            "p_order_id": orders[0]["id"], "p_order_version": snapshot["order_updated_at"],
            "p_supplier_version": snapshot["supplier_updated_at"], "p_attachment_sha256": digest,
            "p_token_sha256": hashlib.sha256(row.order_token.encode()).hexdigest(),
            "p_quantity": row.quantity, "p_reply": {
                "supplier_status": row.supplier_status, "product_price_cents": row.product_price_cents,
                "shipping_price_cents": row.shipping_price_cents, "total_price_cents": row.total_price_cents,
                "currency": row.currency, "carrier": row.carrier, "tracking_number": row.tracking_number,
                "tracking_url": row.tracking_url, "dispatch_date": row.dispatch_date.isoformat() if row.dispatch_date else None,
            }})
        return result
