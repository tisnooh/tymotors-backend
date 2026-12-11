import asyncio
from unittest.mock import AsyncMock

import pytest
import server
from tests.test_admin_api import client
from tests.test_soyintech_notifications import config


def test_direct_record_route_records_external_evidence_without_payment(client, monkeypatch):
    rpc = AsyncMock(return_value={"recorded": True, "payment_issued": False})
    monkeypatch.setattr(server.db, "rpc", rpc)
    response = client.post("/api/admin/orders/10000000-0000-4000-8000-000000000001/soyintech-direct/record",
        headers={"Authorization": "Bearer admin-test-token"}, json={
            "order_updated_at": "2026-12-11T00:00:00Z", "supplier_updated_at": "2026-12-11T00:00:00Z",
            "supplier_order_reference": "SYNTHETIC-ORDER", "payment_reference": "SYNTHETIC-RECEIPT",
            "amount_cents": 4200, "currency": "USD", "confirm_external_payment": True})
    assert response.status_code == 200 and response.json()["payment_issued"] is False
    assert rpc.await_args.args[0] == "admin_record_soyintech_direct_order"


def test_job_rejects_missing_invalid_and_unconfigured_credentials(client, monkeypatch):
    poll = AsyncMock()
    monkeypatch.setattr(server, "_supplier_csv_inbox", lambda: type("Inbox", (), {"poll_once": poll})())
    monkeypatch.setattr(server, "settings", config(soyintech_csv_job_secret="a" * 32))
    for headers in ({}, {"Authorization": "Bearer wrong"}):
        assert client.post("/api/jobs/soyintech-csv", headers=headers).status_code == 401
    monkeypatch.setattr(server, "settings", config())
    assert client.post("/api/jobs/soyintech-csv", headers={"Authorization": "Bearer " + "a" * 32}).status_code == 401
    poll.assert_not_awaited()


def test_job_calls_only_configured_inbox_without_exposing_credentials(client, monkeypatch):
    poll = AsyncMock(return_value={"status": "disabled", "processed": 0})
    monkeypatch.setattr(server, "settings", config(soyintech_csv_job_secret="a" * 32))
    monkeypatch.setattr(server, "_supplier_csv_inbox", lambda: type("Inbox", (), {"poll_once": poll})())
    response = client.post("/api/jobs/soyintech-csv", headers={"Authorization": "Bearer " + "a" * 32})
    assert response.status_code == 200 and response.json()["status"] == "disabled"
    poll.assert_awaited_once()
    assert "a" * 32 not in response.text


@pytest.mark.parametrize("result,logs,expected", [
    (None, [], "failed"), ({"status": "failed"}, [], "failed"),
    ({"status": "sent"}, [], "sent"),
    ({"status": "duplicate"}, [{"status": "failed"}], "failed"),
    ({"status": "duplicate"}, [{"status": "queued"}], "failed"),
    ({"status": "duplicate"}, [{"status": "sent"}], "duplicate"),
])
def test_tracking_callback_requires_actual_sent_log(monkeypatch, result, logs, expected):
    send = AsyncMock(return_value=result)
    monkeypatch.setattr(server, "_send_order_email", send)
    monkeypatch.setattr(server.db, "select", AsyncMock(return_value=logs))
    assert asyncio.run(server._supplier_shipped_email("fixture"))["status"] == expected
    send.assert_awaited_once_with("order_shipped", "fixture", preserve_uncertain_delivery=True)


def test_csv_configuration_rejects_partial_activation():
    with pytest.raises(RuntimeError, match="dedicated secret"):
        config(soyintech_csv_job_secret="short").validate()
    with pytest.raises(RuntimeError, match="dedicated signing secret"):
        config(soyintech_csv_exchange_enabled=True).validate()
    with pytest.raises(RuntimeError, match="professional mailbox"):
        config(soyintech_csv_exchange_enabled=True, soyintech_csv_signing_secret="s" * 32,
               soyintech_csv_inbox_enabled=True).validate()
