from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import formataddr
import re
import smtplib
import ssl
from typing import Any, Callable

import httpx

from app.config import Settings
from app.services.email_templates import EmailContent
from app.supabase_rest import SupabaseError


class EmailService:
    def __init__(self, settings: Settings, db: Any, transport: Callable[[str, EmailContent], str | None] | None = None):
        self.settings = settings
        self.db = db
        self.transport = transport or (self._brevo_send if settings.email_provider == "brevo" else self._smtp_send)

    @staticmethod
    def normalize_email(value: str) -> str:
        email = value.strip().lower()
        if len(email) > 254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
            raise ValueError("Invalid email address")
        return email

    async def send(
        self,
        *,
        recipient: str,
        email_type: str,
        content: EmailContent,
        idempotency_key: str,
        user_id: str | None = None,
        order_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        preserve_uncertain_delivery: bool = False,
    ) -> dict[str, Any]:
        recipient = self.normalize_email(recipient)
        try:
            rows = await self.db.insert("email_logs", {
                "user_id": user_id,
                "order_id": order_id,
                "recipient": recipient,
                "email_type": email_type,
                "status": "queued",
                "idempotency_key": idempotency_key,
                "metadata": metadata or {},
            })
        except SupabaseError as error:
            if error.status_code == 409:
                return {"status": "duplicate", "sent": False}
            raise

        log_id = rows[0]["id"]
        return await self._deliver(log_id, recipient, content,
            preserve_uncertain_delivery=preserve_uncertain_delivery, metadata=metadata)

    async def retry_failed(self, log_id: str, recipient: str, content: EmailContent, *,
                           expected_updated_at: str, metadata: dict[str, Any]) -> dict[str, Any]:
        """One atomic claim, only for a conclusively failed delivery reviewed by an admin."""
        return await self._retry_failed(log_id, recipient, content,
            expected_updated_at=expected_updated_at, metadata=metadata)

    async def retry(self, log_id: str, recipient: str, content: EmailContent) -> dict[str, Any]:
        return await self._retry_failed(log_id, recipient, content)

    async def _retry_failed(self, log_id: str, recipient: str, content: EmailContent, *,
                            expected_updated_at: str | None = None,
                            metadata: dict[str, Any] | None = None) -> dict[str, Any]:
        """Claim a failed log once; queued/uncertain deliveries need reconciliation.

        Reading the current version followed by a conditional UPDATE works across
        processes. A process-local lock, or queued -> queued, would not prevent a
        second worker from sending while the first transport call is in flight.
        """
        recipient = self.normalize_email(recipient)
        denied = {"status": "not_retryable", "sent": False, "log_id": log_id}
        rows = await self.db.select("email_logs", params={"id": f"eq.{log_id}",
            "select": "id,status,recipient,metadata,updated_at", "limit": 1})
        if not rows:
            return denied
        row = rows[0]
        current_metadata = row.get("metadata") or {}
        version = row.get("updated_at")
        if (row.get("status") != "failed" or not version
                or current_metadata.get("delivery_uncertain") is not False
                or self.normalize_email(row.get("recipient") or "") != recipient
                or expected_updated_at is not None and version != expected_updated_at):
            return denied
        delivery_metadata = {**current_metadata, **(metadata or {})}
        claimed = await self.db.update("email_logs", {
            "status": "queued", "error_message": None, "metadata": delivery_metadata,
        }, params={"id": f"eq.{log_id}", "status": "eq.failed", "updated_at": f"eq.{version}"})
        if not claimed:
            return denied
        return await self._deliver(log_id, recipient, content,
            preserve_uncertain_delivery=True, metadata=delivery_metadata)

    async def _deliver(self, log_id: str, recipient: str, content: EmailContent, *,
                       preserve_uncertain_delivery: bool = False, metadata: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self.settings.email_enabled:
            await self._mark_failed(log_id, "Email delivery is not configured",
                metadata={**(metadata or {}), "delivery_uncertain": False, "retryable": True})
            return {"status": "failed", "sent": False, "log_id": log_id}
        try:
            message_id = await asyncio.to_thread(self.transport, recipient, content)
            await self.db.update("email_logs", {
                "status": "sent", "provider_message_id": message_id,
                "sent_at": datetime.now(timezone.utc).isoformat(), "error_message": None,
            }, params={"id": f"eq.{log_id}", "status": "eq.queued"})
            return {"status": "sent", "sent": True, "log_id": log_id}
        except Exception as error:  # Delivery must never roll back a paid order.
            rejected = ((isinstance(error, httpx.HTTPStatusError)
                         and error.response.status_code in {400, 401, 403, 404, 413, 422, 429})
                        or (isinstance(error, smtplib.SMTPResponseException) and 400 <= error.smtp_code <= 599)
                        or isinstance(error, smtplib.SMTPRecipientsRefused))
            failure_metadata = {**(metadata or {}), "delivery_uncertain": not rejected, "retryable": rejected}
            if preserve_uncertain_delivery:
                # Timeouts, 5xx and a failed log update can follow provider acceptance.
                # Never turn these ambiguous outcomes into an automatic resend.
                reason = "Provider rejected notification" if rejected else "Delivery outcome uncertain; verify with provider before any resend"
                await self.db.update("email_logs", {"status": "failed", "error_message": reason,
                    "metadata": failure_metadata},
                    params={"id": f"eq.{log_id}", "status": "eq.queued"})
                return {"status": "failed", "sent": False, "log_id": log_id}
            # The generic customer-email path needs the same uncertainty guard
            # as supplier mail, even when it retains its historic error wording.
            await self._mark_failed(log_id, f"{type(error).__name__}: email delivery failed",
                metadata=failure_metadata)
            return {"status": "failed", "sent": False, "log_id": log_id}

    async def _mark_failed(self, log_id: str, reason: str, *, metadata: dict[str, Any] | None = None) -> None:
        await self.db.update("email_logs", {"status": "failed", "error_message": reason[:500],
            **({"metadata": metadata} if metadata is not None else {})}, params={"id": f"eq.{log_id}"})

    def _smtp_send(self, recipient: str, content: EmailContent) -> str | None:
        message = EmailMessage()
        message["Subject"] = content.subject
        message["From"] = formataddr((self.settings.email_from_name, self.settings.email_from_address))
        message["To"] = recipient
        message["Reply-To"] = self.settings.email_reply_to
        message.set_content(content.text)
        message.add_alternative(content.html, subtype="html")
        for attachment in content.attachments:
            maintype, subtype = attachment.content_type.split("/", 1)
            message.add_attachment(attachment.content, maintype=maintype, subtype=subtype, filename=attachment.name)

        with smtplib.SMTP(self.settings.smtp_host, self.settings.smtp_port, timeout=20) as smtp:
            smtp.ehlo()
            if self.settings.smtp_use_tls:
                smtp.starttls(context=ssl.create_default_context())
                smtp.ehlo()
            smtp.login(self.settings.smtp_username, self.settings.smtp_password)
            smtp.send_message(message)
        return message.get("Message-ID")

    def _brevo_send(self, recipient: str, content: EmailContent) -> str | None:
        response = httpx.post(
            self.settings.brevo_api_url,
            headers={
                "accept": "application/json",
                "api-key": self.settings.brevo_api_key,
                "content-type": "application/json",
            },
            json={
                "sender": {
                    "name": self.settings.email_from_name,
                    "email": self.settings.email_from_address,
                },
                "to": [{"email": recipient}],
                "replyTo": {
                    "name": self.settings.email_from_name,
                    "email": self.settings.email_reply_to,
                },
                "subject": content.subject,
                "htmlContent": content.html,
                "textContent": content.text,
                **({"attachment": [{"name": item.name, "content": base64.b64encode(item.content).decode("ascii")}
                                    for item in content.attachments]} if content.attachments else {}),
            },
            timeout=20,
        )
        response.raise_for_status()
        payload = response.json()
        return payload.get("messageId")
