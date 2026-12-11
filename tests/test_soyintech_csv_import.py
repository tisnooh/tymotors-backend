import asyncio
import csv
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.soyintech_csv import export_supplier_csv
from app.services.soyintech_csv_import import SoyintechCsvImporter
from app.services.soyintech_notifications import SoyintechNotifications

SECRET = "synthetic-signing-secret-for-csv-tests"


def preview():
    return {"snapshot": {"order_id": "order-fixture", "order_number": "TY-TEST",
        "order_updated_at": "2026-12-08T10:00:00Z", "supplier_updated_at": "2026-12-08T10:00:00Z",
        "customer_name": "Test Recipient", "customer_phone": "+33 6 12 34 56 78",
        "shipping_address": {"line1": "Test Street", "line2": "", "postal_code": "75001", "city": "Paris", "country": "FR"},
        "lines": [{"sku": "TY-BMW-F30-F32-MIRROR-CAPS", "supplier_reference": "MR3BF2021", "quantity": 1}]}}


def response(**overrides):
    rows = list(csv.DictReader(io.StringIO(export_supplier_csv(preview(), SECRET).decode("utf-8-sig")), delimiter=";"))
    rows[0].update(supplier_status="accepted", product_price="16", shipping_price="26", total_price="42", currency="USD", **overrides)
    out = io.StringIO(newline="")
    writer = csv.DictWriter(out, fieldnames=rows[0].keys(), delimiter=";")
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue().encode("utf-8-sig")


def service():
    settings = SimpleNamespace(soyintech_csv_exchange_enabled=True, environment="production", stripe_test_mode=False, soyintech_csv_signing_secret=SECRET)
    db = SimpleNamespace(select=AsyncMock(return_value=[{"id": "order-fixture"}]), rpc=AsyncMock(return_value={"status": "recorded", "applied": True, "notify_customer": False}))
    return SoyintechCsvImporter(settings, db, None), db


def test_verified_reply_calls_atomic_rpc_without_repricing(monkeypatch):
    monkeypatch.setattr(SoyintechNotifications, "_load", AsyncMock(return_value=(preview(), [])))
    importer, db = service()
    result = asyncio.run(importer.import_attachment(response(), "caro@soyintech.cn", "imap:77:12:2"))
    assert result["status"] == "recorded"
    args = db.rpc.call_args.args
    assert args[0] == "import_soyintech_csv_reply"
    assert args[1]["p_reply"]["total_price_cents"] == 4200
    assert "price_cents" not in args[1] and "source_id" not in args[1]


def test_tampered_delivery_cannot_write(monkeypatch):
    monkeypatch.setattr(SoyintechNotifications, "_load", AsyncMock(return_value=(preview(), [])))
    importer, db = service()
    with pytest.raises(ValueError):
        asyncio.run(importer.import_attachment(response(city="Lyon"), "nicy@soyintech.cn", "x"))
    db.rpc.assert_not_called()


def test_unpaid_order_and_unexpected_sender_cannot_write(monkeypatch):
    monkeypatch.setattr(SoyintechNotifications, "_load", AsyncMock(return_value=(preview(), [{"code": "payment_not_confirmed"}])))
    for sender in ("nicy@soyintech.cn", "attacker@example.test"):
        importer, db = service()
        with pytest.raises(ValueError):
            asyncio.run(importer.import_attachment(response(), sender, "x"))
        db.rpc.assert_not_called()


def test_duplicate_is_delegated_to_transaction_for_revalidated_email_recovery(monkeypatch):
    monkeypatch.setattr(SoyintechNotifications, "_load", AsyncMock(return_value=(preview(), [])))
    importer, db = service()
    db.rpc.return_value = {"status": "duplicate", "applied": False, "notify_customer": False}
    result = asyncio.run(importer.import_attachment(response(), "nicy@soyintech.cn", "x"))
    assert result == {"status": "duplicate", "applied": False, "notify_customer": False}
    db.rpc.assert_called_once()
