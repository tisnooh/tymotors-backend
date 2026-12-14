import asyncio
from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from unittest.mock import AsyncMock

import pytest

from app.services.email_service import EmailService
from app.services.email_templates import (
    abandoned_cart_message, invoice_available, newsletter_message,
    support_operator_notification, support_receipt, support_reply,
)
from app.services.email_tokens import verify_token
from app.services.marketing_emails import MarketingEmailService, unsubscribe_url


SUBSCRIBER = "10000000-0000-4000-8000-000000000001"
CAMPAIGN = "10000000-0000-4000-8000-000000000002"
CART = "10000000-0000-4000-8000-000000000003"
USER = "10000000-0000-4000-8000-000000000004"
RECIPIENT = "authorized@example.test"


def config(**overrides):
    return SimpleNamespace(**(dict(environment="test", stripe_test_mode=True,
        email_token_secret="test-signing-secret-that-is-long-enough",
        frontend_url="https://www.tymotors.fr") | overrides))


class Db:
    def __init__(self):
        self.tables = {
            "newsletter_subscribers": [{"id": SUBSCRIBER, "email": RECIPIENT,
                "status": "subscribed", "confirmed_at": "2026-12-01T00:00:00Z",
                "consent_at": "2026-12-01T00:00:00Z", "unsubscribed_at": None, "user_id": USER}],
            "newsletter_campaigns": [{"id": CAMPAIGN, "subject": "Nouveautés TYMotors",
                "content": "Un contenu de test.", "status": "draft", "preview_text": "Sélection"}],
            "carts": [{"id": CART, "user_id": USER, "updated_at": "2026-12-01T00:00:00Z"}],
            "profiles": [{"id": USER, "email": RECIPIENT}],
            "cart_items": [{"cart_id": CART, "quantity": 1}], "orders": [],
        }
        self.calls = []

    async def select(self, table, *, params):
        self.calls.append((table, params))
        rows = self.tables[table]
        for key, value in params.items():
            if isinstance(value, str) and value.startswith("eq."):
                rows = [r for r in rows if str(r.get(key)) == value[3:]]
        return deepcopy(rows[:params.get("limit", len(rows))])


def service(db=None, cfg=None, recipients=(RECIPIENT,)):
    email = SimpleNamespace(normalize_email=EmailService.normalize_email,
                            send=AsyncMock(return_value={"status": "sent", "sent": True}))
    return MarketingEmailService(cfg or config(), db or Db(), email, test_recipients=recipients), email


def test_campaign_is_allowlisted_confirmed_signed_and_idempotent():
    runner, email = service()
    assert asyncio.run(runner.send_campaign(CAMPAIGN))["sent"] == 1
    call = email.send.await_args.kwargs
    assert call["recipient"] == RECIPIENT and call["email_type"] == "newsletter_campaign"
    assert call["idempotency_key"] == f"test-campaign:{CAMPAIGN}:{SUBSCRIBER}"
    assert call["preserve_uncertain_delivery"] is True
    assert call["content"].subject.startswith("[TEST]")
    assert "Me désinscrire" in call["content"].text
    assert "token=" not in str(call["metadata"])


@pytest.mark.parametrize("field,value", [("status", "pending"), ("status", "unsubscribed"),
    ("confirmed_at", None), ("consent_at", None), ("unsubscribed_at", "2026-12-02")])
def test_no_confirmed_consent_means_no_provider_call(field, value):
    db = Db()
    db.tables["newsletter_subscribers"][0][field] = value
    runner, email = service(db)
    with pytest.raises(ValueError):
        asyncio.run(runner.send_campaign(CAMPAIGN, RECIPIENT))
    email.send.assert_not_awaited()


def test_opt_out_between_preparation_and_send_is_respected():
    db = Db()
    original = db.select
    reads = 0
    async def select(table, *, params):
        nonlocal reads
        if table == "newsletter_subscribers":
            reads += 1
            if reads == 2:
                db.tables[table][0]["status"] = "unsubscribed"
        return await original(table, params=params)
    db.select = select
    runner, email = service(db)
    with pytest.raises(ValueError):
        asyncio.run(runner.send_campaign(CAMPAIGN, RECIPIENT))
    email.send.assert_not_awaited()


def test_no_unauthorized_recipient_or_live_environment():
    for cfg, address in [(config(), "customer@example.test"),
                         (config(environment="production"), RECIPIENT),
                         (config(stripe_test_mode=False), RECIPIENT)]:
        runner, email = service(cfg=cfg)
        with pytest.raises(ValueError):
            asyncio.run(runner.send_campaign(CAMPAIGN, address))
        email.send.assert_not_awaited()
    runner, email = service(recipients=())
    with pytest.raises(ValueError):
        asyncio.run(runner.send_campaign(CAMPAIGN))
    email.send.assert_not_awaited()


def test_unsubscribe_token_contains_only_purpose_id_and_expiry():
    cfg = config()
    url = unsubscribe_url(cfg, SUBSCRIBER)
    token = parse_qs(urlsplit(url).query)["token"][0]
    payload = verify_token(cfg.email_token_secret, token, purpose="newsletter_unsubscribe")
    assert payload["subscriber_id"] == SUBSCRIBER
    assert set(payload) == {"purpose", "subscriber_id", "exp"}
    assert RECIPIENT not in url
    assert verify_token(cfg.email_token_secret, token + "bad", purpose="newsletter_unsubscribe") is None


def test_abandoned_cart_requires_age_owner_nonempty_no_order_and_consent():
    runner, email = service()
    assert asyncio.run(runner.send_abandoned_cart(CART, RECIPIENT,
        now=datetime(2026, 12, 3, tzinfo=timezone.utc)))["status"] == "sent"
    assert email.send.await_args.kwargs["idempotency_key"].startswith("test-abandoned-cart:")
    assert "Prix et disponibilités" in email.send.await_args.kwargs["content"].html
    for table, rows in [("orders", [{"cart_id": CART, "id": CAMPAIGN}]),
                        ("cart_items", []), ("profiles", [{"id": USER, "email": "other@example.test"}])]:
        db = Db()
        db.tables[table] = rows
        runner, email = service(db)
        with pytest.raises(ValueError):
            asyncio.run(runner.send_abandoned_cart(CART, RECIPIENT,
                now=datetime(2026, 12, 3, tzinfo=timezone.utc)))
        email.send.assert_not_awaited()
    runner, email = service()
    with pytest.raises(ValueError, match="not abandoned"):
        asyncio.run(runner.send_abandoned_cart(CART, RECIPIENT,
            now=datetime(2026, 12, 1, tzinfo=timezone.utc)))
    email.send.assert_not_awaited()


def test_recent_or_changed_cart_items_cannot_trigger_a_stale_reminder():
    db = Db()
    db.tables["cart_items"][0]["updated_at"] = "2026-12-03T00:00:00Z"
    runner, email = service(db)
    with pytest.raises(ValueError, match="not abandoned"):
        asyncio.run(runner.send_abandoned_cart(CART, RECIPIENT,
            now=datetime(2026, 12, 3, 1, tzinfo=timezone.utc)))
    email.send.assert_not_awaited()
    db = Db()
    original = db.select
    reads = 0
    async def select(table, *, params):
        nonlocal reads
        if table == "cart_items":
            reads += 1
            if reads == 2:
                db.tables[table][0]["quantity"] = 2
        return await original(table, params=params)
    db.select = select
    runner, email = service(db)
    with pytest.raises(ValueError, match="changed"):
        asyncio.run(runner.send_abandoned_cart(CART, RECIPIENT,
            now=datetime(2026, 12, 3, tzinfo=timezone.utc)))
    email.send.assert_not_awaited()


def test_templates_keep_identity_escape_content_and_do_not_invent_fiscal_invoice():
    urls = ("https://www.tymotors.fr/support/contact", "https://www.tymotors.fr/newsletter/unsubscribe?token=fixture")
    templates = [support_receipt("TEST-1", "<script>", urls[0]),
        support_operator_notification("TEST-1", "<script>", RECIPIENT, "Objet", "<script>", urls[0]),
        support_reply("TEST-1", "Objet", "<script>", urls[0]),
        newsletter_message("Objet", "<script>", urls[1], is_test=True),
        abandoned_cart_message([{"product_name": "<script>", "quantity": 1}], urls[0], urls[1], is_test=True)]
    for content in templates:
        assert "<script>" not in content.html and "&lt;script&gt;" in content.html
        assert "#E10600" in content.html and "#F2C94C" in content.html
        assert 'max-width:480px' in content.html
    with pytest.raises(ValueError, match="legally verified"):
        invoice_available("2026-001", urls[0])
    specimen = invoice_available("TEST-001", urls[0], is_test=True)
    assert "SPECIMEN" in specimen.subject and "sans valeur fiscale" in specimen.text
    assert invoice_available("2026-001", urls[0], legal_verified=True, issued=True).subject == "TYMotors — facture 2026-001"


@pytest.mark.parametrize("url", ["javascript:alert(1)", "http://example.test/", "https://user:password@example.test/"])
def test_new_action_links_reject_unsafe_urls(url):
    with pytest.raises(ValueError):
        support_receipt("TEST-1", "Objet", url)
