from email.message import EmailMessage
from types import SimpleNamespace

import pytest

from app.services.soyintech_csv_inbox import MAX_MESSAGE_BYTES, read_supplier_attachments


def config():
    return SimpleNamespace(soyintech_imap_host="imap.example.test", soyintech_imap_username="contact@tymotors.fr", soyintech_imap_password="synthetic-test-secret")


class Mailbox:
    def __init__(self, body, size=None):
        self.body, self.size, self.calls = body, size or len(body), []

    def login(self, *_):
        return "OK", []

    def select(self, folder, readonly):
        self.calls.append(("select", folder, readonly))
        return "OK", [b"1"]

    def response(self, name):
        return name, [b"77"]

    def uid(self, operation, *args):
        self.calls.append((operation, *args))
        if operation == "search":
            return "OK", [b"12"]
        if args[1] == "(RFC822.SIZE)":
            return "OK", [f"1 (UID 12 RFC822.SIZE {self.size})".encode()]
        return "OK", [(b"1 (BODY[])", self.body), b")"]

    def logout(self):
        self.calls.append(("logout",))


def message(sender="Nicy <nicy@soyintech.cn>"):
    msg = EmailMessage()
    msg["From"] = sender
    msg.set_content("Supplier reply")
    msg.add_attachment(b"synthetic,csv\n", maintype="text", subtype="csv", filename="orders.csv")
    return msg.as_bytes()


def test_read_only_intake_preserves_mail_and_source_identity():
    mailbox = Mailbox(message())
    rows = read_supplier_attachments(config(), connection_factory=lambda *a, **k: mailbox)
    assert len(rows) == 1 and rows[0].sender == "nicy@soyintech.cn"
    assert rows[0].source_id == "imap:77:12:2"
    assert ("select", "INBOX", True) in mailbox.calls
    assert ("fetch", b"12", "(BODY.PEEK[])") in mailbox.calls
    assert not any(call[0] in {"store", "expunge", "delete"} for call in mailbox.calls)


def test_oversize_mail_is_not_downloaded():
    mailbox = Mailbox(message(), MAX_MESSAGE_BYTES + 1)
    assert read_supplier_attachments(config(), connection_factory=lambda *a, **k: mailbox) == ()
    assert not any("(BODY.PEEK[])" in call for call in mailbox.calls)


def test_unexpected_and_ambiguous_senders_are_rejected():
    for sender in ("other@example.test", "nicy@soyintech.cn, other@example.test"):
        mailbox = Mailbox(message(sender))
        assert read_supplier_attachments(config(), connection_factory=lambda *a, **k: mailbox) == ()


def test_missing_configuration_fails_before_network():
    cfg = config()
    cfg.soyintech_imap_password = ""
    with pytest.raises(ValueError):
        read_supplier_attachments(cfg, connection_factory=lambda *a, **k: pytest.fail("must not connect"))


def test_cursor_skips_processed_uid_and_uidvalidity_change_replays_safely():
    mailbox = Mailbox(message())
    checkpoints = []
    rows = read_supplier_attachments(config(), connection_factory=lambda *a, **k: mailbox,
        after_uid=12, uidvalidity="77", on_scanned=lambda *v: checkpoints.append(v))
    assert rows == () and checkpoints == [("77", 12)]
    assert not any(call[0] == "fetch" for call in mailbox.calls)
    assert len(read_supplier_attachments(config(), connection_factory=lambda *a, **k: Mailbox(message()),
        after_uid=12, uidvalidity="76")) == 1


def test_customer_notification_failure_cannot_be_reported_as_completed(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock
    from app.services.soyintech_csv_inbox import SoyintechCsvInbox, SupplierAttachment
    from app.services.soyintech_csv_import import SoyintechCsvImporter
    cfg = config()
    cfg.soyintech_csv_inbox_enabled = cfg.soyintech_csv_exchange_enabled = True
    cfg.environment, cfg.stripe_test_mode = "production", False
    cfg.soyintech_csv_signing_secret = "synthetic-signing-secret-for-tests"
    monkeypatch.setattr(SoyintechCsvImporter, "import_attachment", AsyncMock(return_value={"status": "shipped", "notify_customer": True, "order_id": "fixture"}))
    inbox = SoyintechCsvInbox(cfg, None, None,
        reader=lambda _: (SupplierAttachment("imap:77:12:2", "nicy@soyintech.cn", b"fixture"),),
        on_shipped=AsyncMock(return_value={"status": "failed"}))
    with pytest.raises(RuntimeError, match="notification pending"):
        asyncio.run(inbox.poll_once())
