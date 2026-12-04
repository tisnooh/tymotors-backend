import asyncio
from copy import deepcopy
from dataclasses import replace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

import server
from app.config import get_settings
from app.services.email_service import EmailService
from app.services.soyintech_notifications import EMAIL_TYPE, RECIPIENT, SoyintechNotifications
from app.supabase_rest import SupabaseError
from tests.test_admin_api import ADMIN, CUSTOMER, client
from tests.test_email_system import settings
from tests.test_soyintech_direct import dossier
from tests.test_stripe_configuration import SIGNING_SECRET, signed_payload


def config(**overrides):
    return settings(environment="production", stripe_mode="live", stripe_secret_key="sk_live_synthetic_fixture",
        stripe_webhook_secret=SIGNING_SECRET, email_provider="brevo", brevo_api_key="synthetic-mail-key",
        email_from_address="contact@tymotors.fr", email_reply_to="contact@tymotors.fr",
        soyintech_paid_notifications_enabled=True, **overrides)


class NotificationDb:
    """An isolated ledger implementing uniqueness and conditional update claims."""
    def __init__(self):
        self.args = dossier()
        self.order, self.items, self.supplier, self.sources = self.args
        self.order.update(stripe_session_id="cs_live_synthetic", stripe_payment_intent_id="pi_synthetic",
                          total_cents=13800, currency="EUR", status="processing")
        self.order["shipping_address"].update(recipient_name="Shipping Recipient", recipient_phone="+33 6 12 34 56 78")
        self.supplier["status"] = "pending_validation"
        self.logs, self.events, self.reads, self.writes = [], {}, [], []
        self.revision = 0

    async def select(self, table, *, params=None):
        self.reads.append((table, params))
        if table == "profiles":
            ident = (params or {}).get("id", "").removeprefix("eq.")
            return [{"id": ident, "role": "admin" if ident == ADMIN else "customer"}]
        if table == "email_logs":
            return deepcopy(self.logs)
        if table == "stripe_events":
            event = self.events.get(params["event_id"].removeprefix("eq."))
            return [deepcopy(event)] if event else []
        return deepcopy({"orders": [self.order], "order_items": self.items,
                         "supplier_orders": [self.supplier], "supplier_order_items": self.sources}[table])

    async def insert(self, table, payload, **_kwargs):
        self.writes.append((table, deepcopy(payload)))
        if table == "email_logs":
            if any(row["idempotency_key"] == payload["idempotency_key"] for row in self.logs):
                raise SupabaseError(409, "duplicate")
            row = {**deepcopy(payload), "id": CUSTOMER, "created_at": "2026-12-04T10:00:00+00:00",
                   "updated_at": "2026-12-04T10:00:00+00:00", "sent_at": None}
            self.logs.append(row)
            return [deepcopy(row)]
        if table == "stripe_events":
            if payload["event_id"] in self.events:
                raise SupabaseError(409, "duplicate")
            self.events[payload["event_id"]] = deepcopy(payload)
        return [{"id": CUSTOMER}]

    async def update(self, table, payload, *, params):
        self.writes.append((table, deepcopy(payload)))
        if table == "email_logs":
            matches = [row for row in self.logs if all(str(row.get(key)) == value.removeprefix("eq.")
                       for key, value in params.items())]
            for row in matches:
                self.revision += 1
                row.update(deepcopy(payload), updated_at=f"2026-12-04T10:00:{self.revision:02d}+00:00")
            return deepcopy(matches)
        if table == "orders":
            self.order.update(payload)
        if table == "stripe_events":
            self.events[params["event_id"].removeprefix("eq.")].update(payload)
        return [{"id": ADMIN}]

    async def rpc(self, name, payload):
        self.writes.append((name, deepcopy(payload)))
        assert name == "complete_paid_order"
        self.order.update(payment_status="paid", status="processing")
        self.order["shipping_address"] = payload["p_shipping_address"]
        return True


def service(db=None, transport=None, cfg=None):
    db = db or NotificationDb()
    calls = []

    def deliver(recipient, content):
        calls.append((recipient, content))
        return transport(recipient, content) if transport else "provider-synthetic"

    cfg = cfg or config()
    return SoyintechNotifications(cfg, db, EmailService(cfg, db, transport=deliver)), db, calls


def provider_error(code):
    def fail(*_args):
        response = httpx.Response(code, request=httpx.Request("POST", "https://example.test/mail"))
        raise httpx.HTTPStatusError("private provider body", request=response.request, response=response)
    return fail


def test_notification_is_not_an_order_and_uses_paid_snapshots_even_before_supplier_approval():
    notifier, db, calls = service()
    assert asyncio.run(notifier.notify_paid_order(ADMIN))["status"] == "sent"
    assert db.supplier["status"] == "pending_validation"
    recipient, content = calls[0]
    assert recipient == RECIPIENT
    assert "paid-customer-order notification" in content.text and "not a supplier purchase order" in content.text
    assert "2 pair(s)" in content.text and "MR3BF2021" in content.text
    assert "Do not purchase, manufacture or dispatch" in content.text
    assert "42" not in content.text
    assert db.logs[0]["email_type"] == EMAIL_TYPE
    assert db.logs[0]["idempotency_key"] == f"soyintech:paid:{ADMIN}"
    assert not any(table not in {"email_logs"} for table, _ in db.writes)


def test_replays_and_concurrent_notifications_claim_one_ledger_entry():
    notifier, db, calls = service()

    async def run():
        results = await asyncio.gather(*(notifier.notify_paid_order(ADMIN) for _ in range(6)))
        results.append(await notifier.notify_paid_order(ADMIN))
        return results

    results = asyncio.run(run())
    assert len(calls) == len(db.logs) == 1
    assert sum(result["sent"] for result in results) == 1
    assert sum(result["status"] == "duplicate" for result in results) == 6


@pytest.mark.parametrize("mutation", ["test", "diagnostic", "unpaid", "wrong_supplier", "wrong_ref", "wrong_sku",
                                      "f32", "missing_phone", "missing_recipient", "mixed", "wrong_session", "supplier_cancelled"])
def test_ineligible_orders_never_send_or_create_email_logs(mutation):
    notifier, db, calls = service()
    if mutation == "test": db.order["is_test"] = True
    if mutation == "diagnostic": db.order["sales_channel"] = "diagnostic"
    if mutation == "unpaid": db.order["payment_status"] = "unpaid"
    if mutation == "wrong_supplier": db.sources[0]["supplier_name"] = "GZTM"
    if mutation == "wrong_ref": db.sources[0]["supplier_reference"] = "OTHER"
    if mutation == "wrong_sku": db.items[0]["sku"] = "SIMILAR-SKU"
    if mutation == "f32": db.items[0]["selected_vehicle"]["chassis"] = "F32"
    if mutation == "missing_phone":
        db.order["customer_phone"] = None
        db.order["shipping_address"]["recipient_phone"] = None
    if mutation == "missing_recipient": db.order["shipping_address"].pop("recipient_name")
    if mutation == "wrong_session": db.order["stripe_session_id"] = "cs_test_fixture"
    if mutation == "supplier_cancelled": db.supplier["status"] = "cancelled"
    if mutation == "mixed":
        db.items.append({**deepcopy(db.items[0]), "id": "other-item"})
        db.sources.append({**deepcopy(db.sources[0]), "order_item_id": "other-item", "supplier_name": "Other supplier"})
    assert asyncio.run(notifier.notify_paid_order(ADMIN))["sent"] is False
    assert not calls and not db.logs and not db.writes


@pytest.mark.parametrize("environment,stripe_mode,override,enabled", [
    ("test", "test", None, False), ("test", "live", None, False),
    ("production", "test", None, False), ("production", "live", None, True),
    ("production", "live", "false", False), ("production", "live", "true", True),
])
def test_authorized_rollout_defaults_only_live_production_on_with_explicit_kill_switch(monkeypatch, environment, stripe_mode, override, enabled):
    monkeypatch.delenv("SOYINTECH_PAID_NOTIFICATIONS_ENABLED", raising=False)
    monkeypatch.setenv("ENVIRONMENT", environment)
    monkeypatch.setenv("STRIPE_MODE", stripe_mode)
    if override is not None:
        monkeypatch.setenv("SOYINTECH_PAID_NOTIFICATIONS_ENABLED", override)
    get_settings.cache_clear()
    assert get_settings().soyintech_paid_notifications_enabled is enabled
    get_settings.cache_clear()


def test_explicit_feature_off_does_not_read_or_write_orders():
    notifier, db, calls = service(cfg=replace(config(), soyintech_paid_notifications_enabled=False))
    assert asyncio.run(notifier.notify_paid_order(ADMIN))["status"] == "not_enabled"
    assert not db.reads and not db.writes and not calls


@pytest.mark.parametrize("overrides", [{"environment": "test"}, {"stripe_mode": "test"},
    {"email_from_address": "personal@example.test"}, {"email_reply_to": "personal@example.test"},
    {"email_provider": "smtp"}, {"brevo_api_key": ""}, {"email_enabled": False}])
def test_live_professional_brevo_configuration_is_required(overrides):
    notifier, db, calls = service(cfg=replace(config(), **overrides))
    assert asyncio.run(notifier.notify_paid_order(ADMIN))["sent"] is False
    assert not calls and not db.logs


def test_known_provider_rejection_can_be_retried_once_concurrently_with_version_claim():
    notifier, db, calls = service(transport=provider_error(429))
    assert asyncio.run(notifier.notify_paid_order(ADMIN))["status"] == "failed"
    state = asyncio.run(notifier.status(ADMIN))
    assert state["delivery"]["can_retry"] is True
    assert db.logs[0]["metadata"]["delivery_uncertain"] is False
    # Webhook replay does not blindly retry a failed notification.
    assert asyncio.run(notifier.notify_paid_order(ADMIN))["status"] == "duplicate"
    assert len(calls) == 1
    notifier.email_service.transport = lambda *_args: "provider-retried"
    version = state["delivery"]["updated_at"]

    async def retry_concurrently():
        return await asyncio.gather(*(notifier.retry(ADMIN, version) for _ in range(2)), return_exceptions=True)

    results = asyncio.run(retry_concurrently())
    assert sum(isinstance(result, dict) and result["delivery"] == "sent" for result in results) == 1
    assert db.logs[0]["status"] == "sent"
    assert asyncio.run(notifier.status(ADMIN))["delivery"]["can_retry"] is False


@pytest.mark.parametrize("failure", [provider_error(500), provider_error(503),
                                      lambda *_args: (_ for _ in ()).throw(httpx.ReadTimeout("private timeout"))])
def test_ambiguous_provider_failure_is_never_retryable(failure):
    notifier, db, calls = service(transport=failure)
    assert asyncio.run(notifier.notify_paid_order(ADMIN))["status"] == "failed"
    state = asyncio.run(notifier.status(ADMIN))
    assert state["delivery"]["can_retry"] is False
    assert {"code": "delivery_outcome_uncertain"} in state["blockers"]
    assert "private" not in str(state) and "synthetic-mail-key" not in str(state)
    with pytest.raises(Exception) as rejected:
        asyncio.run(notifier.retry(ADMIN, state["delivery"]["updated_at"]))
    assert rejected.value.status_code == 409
    assert len(calls) == 1


def test_address_change_after_failed_send_prevents_retry_of_changed_notification():
    notifier, db, calls = service(transport=provider_error(429))
    asyncio.run(notifier.notify_paid_order(ADMIN))
    db.order["shipping_address"]["line1"] = "Changed address"
    state = asyncio.run(notifier.status(ADMIN))
    assert state["delivery"]["can_retry"] is False
    assert {"code": "notification_snapshot_changed"} in state["blockers"]


def test_provider_acceptance_with_failed_success_log_is_ambiguous_and_not_retried():
    notifier, db, calls = service()
    original_update = db.update

    async def fail_sent_update(table, payload, *, params):
        if table == "email_logs" and payload.get("status") == "sent":
            raise RuntimeError("private database failure after provider acceptance")
        return await original_update(table, payload, params=params)

    db.update = fail_sent_update
    assert asyncio.run(notifier.notify_paid_order(ADMIN))["status"] == "failed"
    state = asyncio.run(notifier.status(ADMIN))
    assert state["delivery"]["can_retry"] is False
    assert db.logs[0]["metadata"]["delivery_uncertain"] is True
    assert len(calls) == 1


def test_queued_delivery_is_not_retryable_even_when_old():
    notifier, db, calls = service()
    asyncio.run(notifier.notify_paid_order(ADMIN))
    db.logs[0].update(status="queued", created_at="2020-01-01T00:00:00+00:00")
    state = asyncio.run(notifier.status(ADMIN))
    assert state["delivery"]["can_retry"] is False


def test_stale_log_version_prevents_known_failed_notification_retry():
    notifier, db, calls = service(transport=provider_error(429))
    asyncio.run(notifier.notify_paid_order(ADMIN))
    with pytest.raises(Exception) as rejected:
        asyncio.run(notifier.retry(ADMIN, "2020-01-01T00:00:00+00:00"))
    assert rejected.value.status_code == 409 and len(calls) == 1


def test_log_storage_failure_is_reported_without_propagating_to_payment():
    notifier, db, calls = service()
    db.insert = AsyncMock(side_effect=RuntimeError("private database failure"))
    assert asyncio.run(notifier.notify_paid_order(ADMIN)) == {"status": "failed", "sent": False}
    assert not calls


def install_webhook(monkeypatch, notifier, db):
    monkeypatch.setattr(server, "settings", notifier.settings)
    monkeypatch.setattr(server, "email_service", notifier.email_service)
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(server, "_send_order_email", AsyncMock())


def checkout_event(db, *, event_id="evt_live_synthetic", payment_status="paid", amount=None):
    return {"id": event_id, "type": "checkout.session.completed", "livemode": True,
        "data": {"object": {"id": db.order["stripe_session_id"], "object": "checkout.session",
            "metadata": {"order_id": ADMIN}, "client_reference_id": ADMIN, "payment_status": payment_status,
            "amount_total": db.order["total_cents"] if amount is None else amount, "currency": "eur",
            "payment_intent": "pi_synthetic", "customer_details": {"name": "Billing Name", "phone": "+33 6 12 34 56 78"},
            "shipping_details": {"name": "Shipping Recipient", "address": db.order["shipping_address"]}}}}


def test_signed_webhook_only_notifies_after_payment_transaction_and_deduplicates_events(monkeypatch):
    notifier, db, calls = service()
    db.order["payment_status"] = "unpaid"
    install_webhook(monkeypatch, notifier, db)
    client = TestClient(server.app)
    body, headers = signed_payload(checkout_event(db))
    assert client.post("/api/stripe/webhook", content=body, headers=headers).status_code == 200
    assert db.order["payment_status"] == "paid" and len(calls) == 1
    assert "Shipping Recipient" in calls[0][1].text and "Billing Name" not in calls[0][1].text
    assert db.order["shipping_address"]["recipient_phone_source"] == "customer_details"
    assert next(i for i, (name, _) in enumerate(db.writes) if name == "complete_paid_order") < next(i for i, (name, _) in enumerate(db.writes) if name == "email_logs")
    assert client.post("/api/stripe/webhook", content=body, headers=headers).json()["duplicate"] is True
    body2, headers2 = signed_payload(checkout_event(db, event_id="evt_live_second_event"))
    assert client.post("/api/stripe/webhook", content=body2, headers=headers2).status_code == 200
    assert len(calls) == 1


@pytest.mark.parametrize("case,expected", [("unsigned", 400), ("unpaid", 200), ("wrong_total", 500)])
def test_invalid_or_unpaid_webhooks_cannot_send_supplier_email(monkeypatch, case, expected):
    notifier, db, calls = service()
    install_webhook(monkeypatch, notifier, db)
    body, headers = signed_payload(checkout_event(db, payment_status="unpaid" if case == "unpaid" else "paid",
                                                amount=1 if case == "wrong_total" else None))
    if case == "unsigned": headers = {}
    assert TestClient(server.app).post("/api/stripe/webhook", content=body, headers=headers).status_code == expected
    assert not calls and not db.logs


def test_notification_failure_does_not_fail_signed_payment_webhook(monkeypatch):
    notifier, db, calls = service(transport=provider_error(503))
    install_webhook(monkeypatch, notifier, db)
    body, headers = signed_payload(checkout_event(db))
    assert TestClient(server.app).post("/api/stripe/webhook", content=body, headers=headers).status_code == 200
    assert db.order["payment_status"] == "paid" and db.logs[0]["status"] == "failed"
    assert db.events["evt_live_synthetic"]["status"] == "completed"


def test_new_payment_captures_shipping_name_and_prefers_shipping_phone(monkeypatch):
    notifier, db, calls = service()
    install_webhook(monkeypatch, notifier, db)
    event = checkout_event(db)
    event["data"]["object"]["shipping_details"]["phone"] = "+33 7 11 22 33 44"
    body, headers = signed_payload(event)
    assert TestClient(server.app).post("/api/stripe/webhook", content=body, headers=headers).status_code == 200
    assert "+33 7 11 22 33 44" in calls[0][1].text
    assert db.order["shipping_address"]["recipient_phone_source"] == "shipping_details"


def test_new_payment_without_delivery_recipient_never_substitutes_billing_name(monkeypatch):
    notifier, db, calls = service()
    install_webhook(monkeypatch, notifier, db)
    event = checkout_event(db)
    event["data"]["object"]["shipping_details"].pop("name")
    body, headers = signed_payload(event)
    assert TestClient(server.app).post("/api/stripe/webhook", content=body, headers=headers).status_code == 200
    assert db.order["payment_status"] == "paid"
    assert not calls and not db.logs


@pytest.mark.parametrize("method,path", [("get", ""), ("post", "/retry")])
@pytest.mark.parametrize("token,status", [(None, 401), ("customer-test-token", 403)])
def test_notification_admin_endpoints_require_admin(client, method, path, token, status):
    response = client.request(method, f"/api/admin/orders/{ADMIN}/soyintech-notification{path}", json={},
                              headers={"Authorization": f"Bearer {token}"} if token else {})
    assert response.status_code == status


def test_admin_status_is_read_only_and_hides_customer_and_provider_secrets(client, monkeypatch):
    import app.admin as admin_module
    notifier, db, calls = service()
    monkeypatch.setattr(admin_module, "get_settings", lambda: notifier.settings)
    monkeypatch.setattr(admin_module, "SoyintechNotifications", lambda *_args: notifier)
    state = client.get(f"/api/admin/orders/{ADMIN}/soyintech-notification",
                       headers={"Authorization": "Bearer admin-test-token"})
    assert state.status_code == 200 and state.json()["status"] == "not_sent"
    assert not db.writes and not calls
    assert "Test Recipient" not in state.text and "synthetic-mail-key" not in state.text
