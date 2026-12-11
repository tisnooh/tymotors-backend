import asyncio
from dataclasses import replace
import hashlib

import pytest
from fastapi import HTTPException

from app.services.email_templates import EmailAttachment
from app.services.soyintech_csv import expected_order_token
from app.services.soyintech_notifications import SoyintechNotifications
from tests.test_soyintech_notifications import config, service, provider_error

SECRET = "synthetic-csv-signing-key-never-production"


def csv_config(**overrides):
    return config(soyintech_csv_exchange_enabled=True, soyintech_csv_signing_secret=SECRET, **overrides)


def test_paid_csv_workflow_attaches_signed_file_without_authorizing_purchase():
    notifier, db, calls = service(cfg=csv_config())
    result = asyncio.run(notifier.notify_paid_order(db.order['id']))
    assert result['sent'] is True
    recipient, content = calls[0]
    assert recipient == 'caro@soyintech.cn'
    assert len(content.attachments) == 1
    assert content.attachments[0].name == 'tymotors-order.csv'
    assert b'order_token' in content.attachments[0].content
    assert 'not a purchase, payment or dispatch authorization' in content.text
    preview, _ = asyncio.run(notifier._load(db.order['id']))
    token = expected_order_token(preview, SECRET)
    assert db.logs[0]['metadata']['exchange_mode'] == 'csv'
    assert db.logs[0]['metadata']['order_token_sha256'] == hashlib.sha256(token.encode()).hexdigest()
    assert asyncio.run(notifier.status(db.order['id']))['automatic_purchase'] is False
    assert all(table == 'email_logs' for table, _ in db.writes)
    assert asyncio.run(notifier.notify_paid_order(db.order['id']))['status'] == 'duplicate'
    assert len(calls) == 1


def test_invalid_csv_signing_configuration_never_sends_customer_data():
    notifier, db, calls = service(cfg=replace(csv_config(), soyintech_csv_signing_secret='short'))
    assert asyncio.run(notifier.notify_paid_order(db.order['id']))['status'] == 'not_eligible'
    assert calls == [] and db.writes == []


def test_attachment_bytes_are_part_of_delivery_fingerprint():
    notifier, db, _ = service(cfg=csv_config())
    preview, _ = asyncio.run(notifier._load(db.order['id']))
    original = notifier._content(preview)
    changed = replace(original, attachments=(EmailAttachment('tymotors-order.csv', b'changed'),))
    assert notifier._fingerprint(original) != notifier._fingerprint(changed)


def test_rotating_csv_key_prevents_retry_of_changed_attachment():
    notifier, db, calls = service(cfg=csv_config(), transport=provider_error(429))
    asyncio.run(notifier.notify_paid_order(db.order['id']))
    before = db.logs[0]['updated_at']
    notifier.settings = replace(notifier.settings, soyintech_csv_signing_secret=SECRET + '-rotated')
    assert asyncio.run(notifier.status(db.order['id']))['delivery']['can_retry'] is False
    with pytest.raises(HTTPException) as error:
        asyncio.run(notifier.retry(db.order['id'], before))
    assert error.value.status_code == 409 and len(calls) == 1


def test_plain_notification_fingerprint_remains_compatible():
    notifier, db, _ = service()
    preview, _ = asyncio.run(notifier._load(db.order['id']))
    content = notifier._content(preview)
    assert content.attachments == ()
    assert notifier._fingerprint(content) == hashlib.sha256(content.text.encode()).hexdigest()
