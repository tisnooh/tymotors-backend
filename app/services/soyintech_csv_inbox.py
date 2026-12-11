"""Bounded, read-only IMAP intake. Never authorizes a supplier payment."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses
import imaplib
import logging
import re
import ssl

ALLOWED_SENDERS = frozenset({"nicy@soyintech.cn", "caro@soyintech.cn"})
MAX_MESSAGE_BYTES = 1024 * 1024
MAX_ATTACHMENT_BYTES = 256 * 1024
MAX_MESSAGES = 20


@dataclass(frozen=True)
class SupplierAttachment:
    source_id: str
    sender: str
    content: bytes


def read_supplier_attachments(settings, *, connection_factory=None, after_uid=0, uidvalidity=None, on_scanned=None) -> tuple[SupplierAttachment, ...]:
    """Fetch small CSV attachments without changing flags or mailbox contents.

    Sender filtering is not authentication: the importer must verify each signed
    order token and reconcile the complete returned row with the current DB.
    """
    if not settings.soyintech_imap_host or not settings.soyintech_imap_username or not settings.soyintech_imap_password:
        raise ValueError("Supplier inbox credentials are not configured")
    if settings.soyintech_imap_username.casefold() != "contact@tymotors.fr":
        raise ValueError("Supplier inbox must be the professional mailbox")
    factory = connection_factory or imaplib.IMAP4_SSL
    client = factory(settings.soyintech_imap_host, 993, ssl_context=ssl.create_default_context(), timeout=20)
    found = []
    try:
        client.login(settings.soyintech_imap_username, settings.soyintech_imap_password)
        status, _ = client.select("INBOX", readonly=True)
        if status != "OK":
            raise RuntimeError("Supplier inbox cannot be opened")
        validity = client.response("UIDVALIDITY")[1]
        if not validity or not validity[0] or not re.fullmatch(rb"[0-9]+", validity[0]):
            raise RuntimeError("Supplier inbox UIDVALIDITY is unavailable")
        status, ids = client.uid("search", None, 'OR FROM "nicy@soyintech.cn" FROM "caro@soyintech.cn"')
        if status != "OK":
            raise RuntimeError("Supplier inbox search failed")
        start = after_uid if str(uidvalidity) == validity[0].decode() else 0
        candidates = sorted((v for v in (ids[0].split() if ids and ids[0] else []) if re.fullmatch(rb"[0-9]+", v) and int(v)>start), key=int)[:MAX_MESSAGES]
        scanned = start
        for uid in candidates:
            if not re.fullmatch(rb"[0-9]+", uid):
                continue
            status, sizes = client.uid("fetch", uid, "(RFC822.SIZE)")
            size_text = b" ".join(part for part in (sizes or []) if isinstance(part, bytes))
            size = re.search(rb"RFC822.SIZE\s+(\d+)", size_text)
            if status != "OK" or not size:
                break
            if not 0 < int(size[1]) <= MAX_MESSAGE_BYTES:
                scanned = int(uid)
                continue
            status, fetched = client.uid("fetch", uid, "(BODY.PEEK[])")
            if status != "OK":
                break
            bodies = [part[1] for part in (fetched or []) if isinstance(part, tuple) and len(part) == 2 and isinstance(part[1], bytes)]
            if len(bodies) != 1 or len(bodies[0]) > MAX_MESSAGE_BYTES:
                scanned = int(uid)
                continue
            scanned = int(uid)
            message = BytesParser(policy=policy.default).parsebytes(bodies[0])
            addresses = getaddresses(message.get_all("From", []))
            if len(addresses) != 1 or addresses[0][1].casefold() not in ALLOWED_SENDERS:
                continue
            sender = addresses[0][1].casefold()
            for index, part in enumerate(message.walk()):
                filename = part.get_filename() or ""
                if part.is_multipart() or part.get_content_disposition() != "attachment" or not filename.casefold().endswith(".csv"):
                    continue
                data = part.get_payload(decode=True)
                if isinstance(data, bytes) and 0 < len(data) <= MAX_ATTACHMENT_BYTES:
                    found.append(SupplierAttachment(f"imap:{validity[0].decode()}:{uid.decode()}:{index}", sender, data))
        if on_scanned:
            on_scanned(validity[0].decode(), scanned)
    finally:
        try:
            client.logout()
        except Exception:
            pass
    return tuple(found)


class SoyintechCsvInbox:
    def __init__(self, settings, db, email_service, *, reader=read_supplier_attachments, on_shipped=None):
        self.settings, self.db, self.email_service, self.reader = settings, db, email_service, reader
        self.on_shipped = on_shipped

    async def poll_once(self):
        if not self.settings.soyintech_csv_inbox_enabled:
            return {"status": "disabled", "processed": 0}
        if (not self.settings.soyintech_csv_exchange_enabled or self.settings.environment != "production"
                or self.settings.stripe_test_mode or len(self.settings.soyintech_csv_signing_secret) < 32):
            return {"status": "not_configured", "processed": 0}
        from app.services.soyintech_csv_import import SoyintechCsvImporter
        importer = SoyintechCsvImporter(self.settings, self.db, self.email_service)
        checkpoint = []
        if self.reader is read_supplier_attachments:
            state = await self.db.select("soyintech_csv_mailbox_state", params={"id": "eq.1", "limit": 1})
            previous = state[0] if state else {}
            attachments = await asyncio.to_thread(self.reader, self.settings,
                after_uid=previous.get("last_uid", 0), uidvalidity=previous.get("uidvalidity"),
                on_scanned=lambda validity, uid: checkpoint.append((validity, uid)))
        else:
            attachments = await asyncio.to_thread(self.reader, self.settings)
        results = []
        pending_notifications = []
        for attachment in attachments:
            try:
                result = await importer.import_attachment(attachment.content, attachment.sender, attachment.source_id)
                results.append(result["status"])
                if result.get("notify_customer") and result.get("order_id"):
                    pending_notifications.append(result["order_id"])
                    if self.on_shipped:
                        delivered = await self.on_shipped(result["order_id"])
                        if not isinstance(delivered, dict) or delivered.get("status") not in {"sent", "duplicate"}:
                            raise RuntimeError("Customer notification pending")
            except (ValueError, KeyError):
                results.append("rejected")
        if checkpoint and (not pending_notifications or self.on_shipped):
            await self.db.rpc("advance_soyintech_mailbox_state", {"p_uidvalidity": int(checkpoint[0][0]), "p_last_uid": checkpoint[0][1]})
        return {"status": "completed", "processed": len(results), "results": results,
                "pending_notifications": list(dict.fromkeys(pending_notifications))}

    async def poll_loop(self):
        while True:
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                # Never expose credentials, mail contents or delivery data in logs.
                logging.getLogger("tymotors").error("Supplier CSV polling failed; checkpoint retained")
            await asyncio.sleep(300)
