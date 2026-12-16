"""Opt-in OrderSync transport. No credentials, partner calls, or order purchases.

Database owns the durable queue; transport never owns payment confirmation.
Only call the worker with server-side store credentials in the selected environment.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
import urllib.error
import urllib.request
from typing import Any, Callable
from urllib.parse import urlsplit


def canonical_json(value: Any) -> bytes:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def signature(body: bytes, secret: str, timestamp: str) -> str:
    return hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()


def verify_callback(body: bytes, secret: str, timestamp: str, supplied: str,
                    *, environment: str = "test", now: int | None = None) -> dict:
    """Verify raw bytes BEFORE JSON parsing. Durable deduplication belongs to DB RPC."""
    if not secret or environment not in {"test", "production"}:
        raise ValueError("Invalid callback configuration")
    now = int(time.time()) if now is None else now
    try:
        instant = int(timestamp)
    except (ValueError, TypeError):
        raise ValueError("Invalid timestamp") from None
    if abs(now - instant) > 300 or len(body) > 65536:
        raise ValueError("Expired or oversized callback")
    if not isinstance(supplied, str) or not hmac.compare_digest(signature(body, secret, timestamp), supplied):
        raise ValueError("Invalid signature")
    event = json.loads(body)
    if not isinstance(event, dict) or not isinstance(event.get("data"), dict):
        raise ValueError("Invalid callback envelope")
    data = event["data"]
    if event.get("type") not in {"shipment.updated", "order.status_changed"}:
        raise ValueError("Unsupported callback event")
    if not event.get("event_id") or not data.get("external_id") or data.get("environment") != environment:
        raise ValueError("Invalid callback identity or environment")
    revision = data.get("revision")
    if isinstance(revision, bool) or not str(revision).isdigit() or not 0 < int(revision) <= 9223372036854775807:
        raise ValueError("Invalid callback revision")
    if data.get("status") not in {"accepted", "available", "preparing", "shipped", "delivered", "cancelled", "issue", "rejected", "return_requested"}:
        raise ValueError("Unsupported callback status")
    if data["status"] == "shipped" and (not data.get("carrier") or not data.get("tracking_number")):
        raise ValueError("Shipment requires carrier and tracking")
    return event


class OrderSyncTransport:
    def __init__(self, base_url: str, store_key: str, signing_secret: str,
                 *, environment: str = "test", opener: Callable | None = None):
        parsed = urlsplit(base_url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("An HTTPS OrderSync origin is required")
        if parsed.path not in {"", "/"} or not store_key or not signing_secret:
            raise ValueError("Invalid transport configuration")
        if environment not in {"test", "production"}:
            raise ValueError("Invalid environment")
        self.url = base_url.rstrip("/") + "/api/v1/events"
        self.key, self.secret, self.environment = store_key, signing_secret, environment
        self.opener = opener or secure_opener()

    def send(self, event: dict, *, now: int | None = None) -> dict:
        if event.get("type") not in {"order.paid", "order.cancelled", "return.requested"}:
            raise ValueError("Unsupported event")
        data = event.get("data", {})
        if data.get("environment") != self.environment:
            raise ValueError("Cross-environment delivery prohibited")
        if event["type"] == "order.paid" and data.get("payment_status") != "paid":
            raise ValueError("Only confirmed paid orders may be sent")
        body = canonical_json(event)
        timestamp = str(int(time.time()) if now is None else now)
        request = urllib.request.Request(self.url, data=body, method="POST", headers={
            "Authorization": "Bearer " + self.key,
            "Content-Type": "application/json",
            "X-OrderSync-Timestamp": timestamp,
            "X-OrderSync-Signature": signature(body, self.secret, timestamp),
        })
        # Reject redirects: credentials and customer data must stay on the configured origin.
        with self.opener(request, timeout=15) as response:
            if response.geturl() != self.url:
                raise ValueError("Unexpected response origin")
            if response.status != 200:
                raise RuntimeError("OrderSync delivery not acknowledged")
            result = json.loads(response.read(65537))
            if not isinstance(result, dict) or result.get("received") is not True:
                raise RuntimeError("OrderSync delivery not acknowledged")
            return result


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "Redirect refused", headers, fp)


def secure_opener():
    return urllib.request.build_opener(NoRedirect()).open


async def drain_once(db, transport: OrderSyncTransport, *, batch_size: int = 20) -> dict:
    """Use dedicated scheduler/process, not payment webhook. RPC leases fence stale workers.

    db implements the existing TYMotors SupabaseRest.rpc(name, payload) method.
    Transport is synchronous; schedule this worker outside ASGI request handling.
    Failures retain queue entries. Error output contains exception class only.
    """
    rows = await db.rpc("ordersync_claim_events", {"p_limit": min(max(batch_size, 1), 20)})
    result = {"sent": 0, "failed": 0}
    for row in rows or []:
        try:
            await asyncio.to_thread(transport.send, row["payload"])
        except Exception as error:
            await db.rpc("ordersync_settle_event", {
                "p_id": row["id"], "p_lease": row["lease_token"],
                "p_success": False, "p_error": type(error).__name__,
            })
            result["failed"] += 1
        else:
            await db.rpc("ordersync_settle_event", {
                "p_id": row["id"], "p_lease": row["lease_token"],
                "p_success": True, "p_error": None,
            })
            result["sent"] += 1
    return result
