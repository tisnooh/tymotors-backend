import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.order_email_outbox import OrderEmailOutbox


@pytest.mark.parametrize(
    "previous,recipient,expected,send_count",
    [
        (None, "owner@example.test", "sent", 1),
        ("sent", "owner@example.test", "sent", 0),
        ("queued", "owner@example.test", "blocked", 0),
        ("ambiguous", "owner@example.test", "blocked", 0),
        ("rejected", "owner@example.test", "sent", 1),
        (None, "changed@example.test", "blocked", 0),
    ],
)
def test_outbox_does_not_repeat_uncertain_delivery(previous, recipient, expected, send_count):
    settings = SimpleNamespace(
        email_outbox_enabled=True, email_test_mode=True, email_test_recipients=("owner@example.test",)
    )
    event = {
        "id": "event", "claim_token": "lease", "order_id": "order",
        "event_key": "order:order:refund_confirmed:500", "kind": "refund_confirmed",
        "amount_cents": 500, "recipient": "owner@example.test", "is_test": True,
    }
    log = {
        "id": "log",
        "recipient": "owner@example.test",
        "status": "failed" if previous in {"ambiguous", "rejected"} else previous,
        "metadata": {"delivery_uncertain": previous != "rejected", "retryable": previous == "rejected"},
    }
    db = SimpleNamespace(
        rpc=AsyncMock(side_effect=[[event], True]),
        select=AsyncMock(side_effect=[
            [{"customer_email": recipient, "is_test": True, "sales_channel": "website"}],
            [log] if previous else [],
        ]),
    )
    send = AsyncMock(return_value={"status": "sent"})
    assert asyncio.run(OrderEmailOutbox(settings, db, send).poll_once())[expected] == 1
    assert send.await_count == send_count
    if send_count:
        send.assert_awaited_once_with(
            "refund_confirmed", "order", amount_cents=500,
            retry_log_id="log" if previous == "rejected" else None,
            expected_recipient="owner@example.test", expected_is_test=True,
        )
    assert db.rpc.await_args.args[1]["p_claim_token"] == "lease"
    assert db.rpc.await_args.args[1]["p_state"] == expected


def test_outbox_test_mode_without_allowlist_claims_nothing():
    settings = SimpleNamespace(email_outbox_enabled=True, email_test_mode=True, email_test_recipients=())
    db = SimpleNamespace(rpc=AsyncMock())
    result = asyncio.run(OrderEmailOutbox(settings, db, AsyncMock()).poll_once())
    assert result["claimed"] == 0
    db.rpc.assert_not_awaited()
