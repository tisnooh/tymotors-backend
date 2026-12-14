import asyncio
from copy import deepcopy
from unittest.mock import AsyncMock

import httpx
import pytest

from app.services.email_service import EmailService
from app.services.email_templates import EmailContent
from app.supabase_rest import SupabaseError, SupabaseRest
from tests.test_email_system import settings


CONTENT = EmailContent("Fixture", "<p>Fixture</p>", "Fixture")


class ClaimDb:
    """Simulate a shared Postgres row and its conditional UPDATE, not a local lock."""

    def __init__(self, *, status="failed", metadata=None, concurrent_reads=False):
        self.row = {"id": "fixture", "status": status, "recipient": "test@example.com",
                    "metadata": metadata if metadata is not None else {"delivery_uncertain": False},
                    "updated_at": "2026-12-11T00:00:00+00:00"}
        self.updates = []
        self.concurrent_reads = concurrent_reads
        self.read_count = 0
        self.read_barrier = asyncio.Event()

    async def select(self, table, *, params):
        assert table == "email_logs" and params["id"] == "eq.fixture"
        snapshot = deepcopy(self.row)
        if self.concurrent_reads:
            self.read_count += 1
            if self.read_count == 2:
                self.read_barrier.set()
            await self.read_barrier.wait()
        return [snapshot]

    async def update(self, table, payload, *, params):
        assert table == "email_logs"
        self.updates.append((deepcopy(payload), deepcopy(params)))
        for field in ("status", "updated_at"):
            if field in params and params[field] != f"eq.{self.row[field]}":
                return []
        self.row.update(deepcopy(payload))
        self.row["updated_at"] = "2026-12-11T00:00:01+00:00"
        return [deepcopy(self.row)]


def test_two_service_instances_cannot_retry_the_same_failed_delivery():
    async def run():
        db = ClaimDb(concurrent_reads=True)
        sent = []

        def transport(recipient, content):
            sent.append(recipient)
            return "fixture-provider-id"

        # Both processes have read exactly the same failed row before claiming.
        first = EmailService(settings(), db, transport=transport)
        second = EmailService(settings(), db, transport=transport)
        result = await asyncio.gather(first.retry("fixture", "test@example.com", CONTENT),
                                      second.retry("fixture", "test@example.com", CONTENT))
        assert sorted(row["status"] for row in result) == ["not_retryable", "sent"]
        assert sent == ["test@example.com"]
        assert db.row["status"] == "sent"

    asyncio.run(run())


@pytest.mark.parametrize("status,metadata", [
    ("queued", {}), ("sent", {}), ("failed", {"delivery_uncertain": True}), ("failed", {}),
])
def test_queued_sent_and_uncertain_logs_never_reach_transport(status, metadata):
    async def run():
        db = ClaimDb(status=status, metadata=metadata)
        service = EmailService(settings(), db, transport=lambda *_: pytest.fail("must not send"))
        assert (await service.retry("fixture", "test@example.com", CONTENT))["status"] == "not_retryable"
        assert db.updates == []
    asyncio.run(run())


def test_retry_failed_cannot_clear_uncertainty_or_ignore_a_stale_version():
    async def run():
        db = ClaimDb(metadata={"delivery_uncertain": True})
        service = EmailService(settings(), db, transport=lambda *_: pytest.fail("must not send"))
        result = await service.retry_failed("fixture", "test@example.com", CONTENT,
            expected_updated_at=db.row["updated_at"], metadata={"delivery_uncertain": False})
        assert result["status"] == "not_retryable"
        db.row["metadata"] = {"delivery_uncertain": False}
        result = await service.retry_failed("fixture", "test@example.com", CONTENT,
            expected_updated_at="2020-01-01T00:00:00+00:00", metadata={})
        assert result["status"] == "not_retryable" and db.updates == []
    asyncio.run(run())


def test_retry_does_not_change_recipient():
    async def run():
        db = ClaimDb()
        service = EmailService(settings(), db, transport=lambda *_: pytest.fail("must not send"))
        result = await service.retry("fixture", "other@example.com", CONTENT)
        assert result["status"] == "not_retryable" and not db.updates
    asyncio.run(run())


def test_retry_timeout_remains_uncertain_and_cannot_be_retried_again():
    async def run():
        db = ClaimDb(metadata={"receipt_text": "fixture", "delivery_uncertain": False})
        sent = []
        def transport(*_):
            sent.append(1)
            raise httpx.ReadTimeout("synthetic timeout")
        service = EmailService(settings(), db, transport=transport)
        assert (await service.retry("fixture", "test@example.com", CONTENT))["status"] == "failed"
        assert db.row["metadata"]["delivery_uncertain"] is True
        assert db.row["metadata"]["receipt_text"] == "fixture"
        assert (await service.retry("fixture", "test@example.com", CONTENT))["status"] == "not_retryable"
        assert len(sent) == 1
    asyncio.run(run())


def test_initial_customer_delivery_timeout_also_blocks_blind_retry():
    async def run():
        db = ClaimDb(status="queued")
        def transport(*_):
            raise httpx.ReadTimeout("synthetic timeout")
        service = EmailService(settings(), db, transport=transport)
        result = await service._deliver("fixture", "test@example.com", CONTENT)
        assert result["status"] == "failed"
        assert db.row["metadata"]["delivery_uncertain"] is True
        assert (await service.retry("fixture", "test@example.com", CONTENT))["status"] == "not_retryable"
    asyncio.run(run())


@pytest.mark.parametrize("code,expected", [(400, 503), (401, 503), (403, 503), (429, 429), (500, 503)])
def test_resend_confirmation_reports_provider_errors_without_response_details(code, expected):
    async def run():
        db = SupabaseRest("https://example.supabase.co", "fixture-secret", "fixture-public")
        db._client = AsyncMock()
        db._client.post.return_value = httpx.Response(code, json={"message": "private provider detail"})
        with pytest.raises(SupabaseError) as error:
            await db.resend_signup_confirmation("test@example.com", "https://example.com/auth/confirm")
        assert error.value.status_code == expected
        assert "private provider detail" not in str(error.value)
    asyncio.run(run())


def test_resend_confirmation_success_preserves_request_contract():
    async def run():
        db = SupabaseRest("https://example.supabase.co", "fixture-secret", "fixture-public")
        db._client = AsyncMock()
        db._client.post.return_value = httpx.Response(200, json={})
        await db.resend_signup_confirmation("test@example.com", "https://example.com/auth/confirm")
        assert db._client.post.await_args.kwargs["json"] == {"type": "signup", "email": "test@example.com"}
    asyncio.run(run())
