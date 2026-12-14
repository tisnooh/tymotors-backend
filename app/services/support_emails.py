"""Send support receipts from persisted requests, preserving all delivery evidence."""
from __future__ import annotations

from app.services.email_templates import support_receipt, support_operator_notification, support_reply


def allowed(settings, email_service, recipient: str) -> bool:
    return (not settings.email_test_mode or email_service.normalize_email(recipient) in
            {email_service.normalize_email(value) for value in settings.email_test_recipients})


async def notify_support(settings, db, email_service, request_id: str) -> dict:
    rows = await db.select("contact_messages", params={"id": f"eq.{request_id}", "limit": 1})
    if not rows:
        return {"status": "unavailable"}
    row = rows[0]
    origin = settings.frontend_url.rstrip("/")
    results = []
    targets = [
        (row["email"], "support_received", support_receipt(request_id, row["subject"], origin + "/support/contact")),
        (settings.email_reply_to or settings.email_from_address, "support_operator",
         support_operator_notification(request_id, row["name"], row["email"], row["subject"], row["message"], origin + "/admin")),
    ]
    for recipient, kind, content in targets:
        if not allowed(settings, email_service, recipient):
            results.append({"status": "test_recipient_excluded", "email_type": kind})
            continue
        results.append(await email_service.send(recipient=recipient, email_type=kind, content=content,
            idempotency_key=f"support:{request_id}:{kind}",
            metadata={"contact_message_id": request_id, "is_test": settings.email_test_mode},
            preserve_uncertain_delivery=True))
    return {"status": "processed", "results": results}


async def send_support_reply(settings, db, email_service, reply_id: str) -> dict:
    replies = await db.select("support_email_replies", params={"id": f"eq.{reply_id}", "limit": 1})
    if not replies:
        raise ValueError("Support reply is unavailable")
    reply = replies[0]
    rows = await db.select("contact_messages", params={"id": f"eq.{reply['contact_message_id']}", "limit": 1})
    if not rows or not allowed(settings, email_service, rows[0]["email"]):
        raise ValueError("Support recipient is not authorized for this mode")
    row = rows[0]
    content = support_reply(row["id"], row["subject"], reply["message"], settings.frontend_url.rstrip("/") + "/support/contact")
    return await email_service.send(recipient=row["email"], email_type="support_reply", content=content,
        idempotency_key=f"support-reply:{reply_id}",
        metadata={"contact_message_id": row["id"], "reply_id": reply_id, "is_test": settings.email_test_mode},
        preserve_uncertain_delivery=True)
