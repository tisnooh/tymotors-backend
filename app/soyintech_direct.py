"""Read-only preparation for a manually reviewed, direct Soyintech order.

No supplier API, email delivery, payment or order mutation occurs here.
Only historical supplier-line snapshots identify the intended supplier.
"""
from __future__ import annotations

import hashlib
import json
import re

PILOT_SKU = "TY-BMW-F30-F32-MIRROR-CAPS"
PILOT_REFERENCE = "MR3BF2021"


def _text(value: object, maximum: int = 200) -> bool:
    return (isinstance(value, str) and 0 < len(value.strip()) <= maximum
            and not any(ord(c) < 32 or ord(c) == 127 for c in value))


def prepare_direct_draft(order: dict, items: list[dict], supplier_order: dict | None,
                         supplier_items: list[dict]) -> dict:
    blockers: list[dict] = []

    def block(code: str, item_id: str | None = None):
        entry = {"code": code}
        if item_id:
            entry["order_item_id"] = item_id
        if entry not in blockers:
            blockers.append(entry)

    if order.get("is_test") is not False or order.get("sales_channel") == "diagnostic":
        block("test_order_excluded")
    if order.get("payment_status") != "paid":
        block("payment_not_confirmed")
    if (order.get("fulfillment_status") in {"cancelled", "shipped", "delivered"}
            or order.get("status") in {"cancelled", "shipped", "delivered", "payment_failed"}):
        block("order_not_dispatchable")
    if order.get("requires_compatibility_review") is not False:
        block("compatibility_review_required")
    if not items or len(items) > 20:
        block("invalid_order_lines")
    if len(supplier_items) != len(items):
        block("supplier_snapshot_mismatch")
    if not supplier_order:
        block("supplier_dossier_missing")
    elif supplier_order.get("status") != "approved":
        block("supplier_approval_required")
    if supplier_order and (supplier_order.get("alibaba_order_id") or supplier_order.get("agent_order_id")):
        block("supplier_order_already_recorded")

    address = order.get("shipping_address")
    address = address if isinstance(address, dict) else {}
    address = {key: address.get(key) for key in ("line1", "line2", "postal_code", "city", "state", "country")}
    if address.get("country") != "FR":
        block("destination_not_verified")
    if (not _text(order.get("customer_name"))
            or not all(_text(address.get(key)) for key in ("line1", "city", "postal_code"))
            or not re.fullmatch(r"\d{5}", str(address.get("postal_code") or ""))
            or any(address.get(key) and not _text(address[key]) for key in ("line2", "state"))):
        block("shipping_address_incomplete")
    phone = order.get("customer_phone")
    if not _text(phone, 30) or not re.fullmatch(r"\+?[\d ().-]{8,30}", str(phone or "")):
        block("shipping_phone_required")

    lines, seen = [], set()
    for item in sorted(items, key=lambda row: str(row.get("id") or "")):
        item_id = str(item.get("id") or "")
        quantity, sku = item.get("quantity"), item.get("sku")
        if (not item_id or item_id in seen or not item.get("product_id")
                or type(quantity) is not int or not 1 <= quantity <= 20):
            block("invalid_order_line", item_id)
        seen.add(item_id)
        if sku != PILOT_SKU:
            block("unsupported_sku", item_id)
        vehicle = item.get("selected_vehicle")
        vehicle = vehicle if isinstance(vehicle, dict) else {}
        fitment = item.get("compatibility_result")
        if (not isinstance(fitment, dict) or fitment.get("status") != "compatible"
                or vehicle.get("brand_slug") != "bmw" or vehicle.get("chassis") != "F30"
                or str(vehicle.get("body_type") or "").casefold() not in {"sedan", "saloon", "berline"}
                or type(vehicle.get("year")) is not int or not 2013 <= vehicle["year"] <= 2018):
            block("pilot_fitment_not_confirmed", item_id)
        matches = [row for row in supplier_items if str(row.get("order_item_id")) == item_id]
        supplier = matches[0] if len(matches) == 1 else {}
        if (not supplier or supplier.get("supplier_order_id") != (supplier_order or {}).get("id")
                or supplier.get("product_id") != item.get("product_id")
                or supplier.get("sku") != sku or supplier.get("quantity") != quantity):
            block("supplier_snapshot_mismatch", item_id)
        if "soyintech" not in str(supplier.get("supplier_name") or "").casefold():
            block("supplier_not_soyintech", item_id)
        if supplier.get("supplier_reference") != PILOT_REFERENCE:
            block("supplier_reference_not_confirmed", item_id)
        lines.append({"order_item_id": item_id, "product_id": item.get("product_id"),
                      "product_name": item.get("product_name"), "sku": sku, "quantity": quantity,
                      "supplier_name": supplier.get("supplier_name"),
                      "supplier_reference": supplier.get("supplier_reference"),
                      "selected_vehicle": {key: vehicle.get(key) for key in ("brand_slug", "chassis", "year", "body_type")}})
    snapshot = {"order_id": order.get("id"), "order_number": order.get("order_number"),
                "order_updated_at": order.get("updated_at"), "payment_status": order.get("payment_status"),
                "is_test": order.get("is_test"), "sales_channel": order.get("sales_channel"),
                "status": order.get("status"), "fulfillment_status": order.get("fulfillment_status"),
                "requires_compatibility_review": order.get("requires_compatibility_review"),
                "customer_name": order.get("customer_name"), "customer_phone": phone,
                "shipping_address": address, "supplier_order_id": (supplier_order or {}).get("id"),
                "supplier_updated_at": (supplier_order or {}).get("updated_at"),
                "supplier_status": (supplier_order or {}).get("status"),
                "alibaba_order_id": (supplier_order or {}).get("alibaba_order_id"),
                "agent_order_id": (supplier_order or {}).get("agent_order_id"), "lines": lines}
    fingerprint = hashlib.sha256(json.dumps(snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()
    # This is plain text for human review, never a provider request or an accepted quote.
    text = "\n".join([
        "INTERNAL DRAFT — NOT SENT. Review recipient, fitment and address before any manual transmission.",
        *( ["BLOCKED — resolve the following issues first: " + ", ".join(b["code"] for b in blockers)] if blockers else []),
        f"Hello Nicy,", f"Please confirm the following direct dropshipping request for TYMotors order {order.get('order_number') or order.get('id')}.",
        "Do not manufacture, purchase or dispatch until we approve your current written quote.",
        "Items:",
        *[f"- {line['quantity']} pair(s), TYMotors SKU {line['sku']}, supplier reference {line['supplier_reference'] or 'UNCONFIRMED'}; BMW F30 saloon 2013–2018 only (not F32)." for line in lines],
        "Delivery recipient:", str(order.get("customer_name") or "MISSING NAME"),
        str(address.get("line1") or "MISSING STREET"), str(address.get("line2") or ""),
        f"{address.get('postal_code') or 'MISSING POSTCODE'} {address.get('city') or 'MISSING CITY'}",
        str(address.get("state") or ""), str(address.get("country") or "MISSING COUNTRY"),
        f"Telephone: {phone or 'MISSING PHONE'}",
        "Please confirm exact variant, availability, total product and France shipping price, currency, taxes/duties and delivery time.",
        "Please provide QC photos of the exact pair before dispatch and neutral packaging: no supplier advertising or supplier-priced sales invoice inside the parcel; retain all legally required customs and transport documents.",
        "Please confirm returns/wrong-item/defect handling. Once manually approved and dispatched, send carrier and tracking number for this order.",
        "No price or payment is approved by this draft. Prior sample quotations do not establish this order's final cost.",
    ])
    return {"provider": "Soyintech", "scope": "manual_direct_supplier_draft",
            "status": "blocked" if blockers else "ready_for_manual_export", "can_export": not blockers,
            "can_order": False, "connected": False, "sent": False,
            "fingerprint": fingerprint, "order_updated_at": order.get("updated_at"),
            "blockers": blockers, "warnings": [{"code": "current_written_quote_required"}, {"code": "manual_transmission_only"}],
            "recipient": {"name": "Nicy Lee", "email": "nicy@soyintech.cn"},
            "draft": {"subject": f"TYMotors — direct dropshipping confirmation — {order.get('order_number') or order.get('id')}", "text": text},
            "snapshot": snapshot}
