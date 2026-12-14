from __future__ import annotations

from typing import Any
from urllib.parse import quote
from uuid import UUID
import base64
import json

import httpx


class SupabaseError(RuntimeError):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class SupabaseRest:
    """Small async PostgREST/Auth client used only by the server.

    The secret/service-role key never leaves the backend. Public/user authorization is
    still enforced at the API boundary and in PostgreSQL RLS for direct clients.
    """

    def __init__(self, url: str, service_key: str, publishable_key: str):
        self.url = url.rstrip("/")
        self.service_key = service_key
        self.publishable_key = publishable_key
        self._client: httpx.AsyncClient | None = None

    async def open(self) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=10.0))

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            raise RuntimeError("Supabase client is not started")
        return self._client

    def _headers(self, *, prefer: str | None = None) -> dict[str, str]:
        headers = {
            "apikey": self.service_key,
            "Content-Type": "application/json",
        }
        # Modern sb_secret_* keys are opaque API keys, not JWTs. Supabase's
        # gateway derives the privileged role from `apikey`; sending the same
        # value as Bearer would make PostgREST reject it as an invalid JWT.
        if not self.service_key.startswith("sb_secret_"):
            headers["Authorization"] = f"Bearer {self.service_key}"
        if prefer:
            headers["Prefer"] = prefer
        return headers

    @staticmethod
    def _detail(response: httpx.Response) -> str:
        try:
            payload = response.json()
            return str(payload.get("message") or payload.get("msg") or payload.get("error_description") or payload.get("error") or "Supabase request failed")
        except Exception:
            return "Supabase request failed"

    async def request(
        self,
        method: str,
        table: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
        prefer: str | None = None,
    ) -> Any:
        response = await self.client.request(
            method,
            f"{self.url}/rest/v1/{quote(table, safe='/')}",
            params=params,
            json=json,
            headers=self._headers(prefer=prefer),
        )
        if response.status_code >= 400:
            raise SupabaseError(response.status_code, self._detail(response))
        if not response.content:
            return None
        return response.json()

    async def select(self, table: str, *, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        return await self.request("GET", table, params=params) or []

    async def page(self, table: str, *, params: dict[str, Any], page: int, limit: int) -> dict[str, Any]:
        response = await self.client.get(
            f"{self.url}/rest/v1/{quote(table, safe='')}",
            params={**params, "limit": limit, "offset": (page - 1) * limit},
            headers=self._headers(prefer="count=exact"),
        )
        if response.status_code >= 400:
            raise SupabaseError(response.status_code, self._detail(response))
        count = response.headers.get("content-range", "*/0").split("/")[-1]
        if not count.isdigit():
            raise SupabaseError(502, "Missing database pagination count")
        total = int(count)
        return {"items": response.json(), "total": total, "page": page, "limit": limit,
                "pages": (total + limit - 1) // limit}

    async def insert(self, table: str, payload: Any, *, upsert: bool = False, on_conflict: str | None = None) -> list[dict[str, Any]]:
        params = {"on_conflict": on_conflict} if on_conflict else None
        prefer = "return=representation"
        if upsert:
            prefer += ",resolution=merge-duplicates"
        return await self.request("POST", table, params=params, json=payload, prefer=prefer) or []

    async def update(self, table: str, payload: dict[str, Any], *, params: dict[str, Any]) -> list[dict[str, Any]]:
        return await self.request("PATCH", table, params=params, json=payload, prefer="return=representation") or []

    async def delete(self, table: str, *, params: dict[str, Any]) -> list[dict[str, Any]]:
        return await self.request("DELETE", table, params=params, prefer="return=representation") or []

    async def rpc(self, function: str, payload: dict[str, Any]) -> Any:
        return await self.request("POST", f"rpc/{function}", json=payload)

    async def get_user(self, access_token: str) -> dict[str, Any] | None:
        response = await self.client.get(
            f"{self.url}/auth/v1/user",
            headers={"apikey": self.publishable_key, "Authorization": f"Bearer {access_token}"},
        )
        if response.status_code == 401:
            return None
        if response.status_code >= 400:
            raise SupabaseError(response.status_code, self._detail(response))
        user = response.json()
        # Supabase verifies signature/expiry first. Decoding alone never authenticates.
        # Auth may still accept an access JWT after sign-out: check the live session
        # on every API authorization, without caching revocation decisions.
        try:
            segment = access_token.split('.')[1]
            claims = json.loads(base64.urlsafe_b64decode(segment + '=' * (-len(segment) % 4)))
            session_id, user_id = str(UUID(claims['session_id'])), str(UUID(user['id']))
            if str(UUID(claims['sub'])) != user_id:
                return None
        except (ValueError, KeyError, IndexError, TypeError):
            return None
        active = await self.rpc('is_auth_session_active', {'p_session_id': session_id, 'p_user_id': user_id})
        return user if active is True else None

    async def generate_password_recovery_token(self, email: str, redirect_to: str) -> str | None:
        response = await self.client.post(
            f"{self.url}/auth/v1/admin/generate_link",
            json={"type": "recovery", "email": email, "redirect_to": redirect_to},
            headers=self._headers(),
        )
        # Admin link generation does not send Supabase's limited, unbranded mail.
        # Never return the token to the public API or include it in an error log.
        if response.status_code == 404:
            return None
        if response.status_code == 429:
            raise SupabaseError(429, "Recovery rate limit")
        if response.status_code >= 400:
            raise SupabaseError(503, "Recovery provider rejected request")
        token = response.json().get("hashed_token")
        if not isinstance(token, str) or not token:
            raise SupabaseError(503, "Recovery provider returned no token")
        return token

    async def sign_in_password(self, email: str, password: str) -> dict[str, Any]:
        response = await self.client.post(
            f'{self.url}/auth/v1/token', params={'grant_type': 'password'},
            json={'email': email, 'password': password}, headers={'apikey': self.publishable_key},
        )
        if response.status_code == 429:
            raise SupabaseError(429, 'Too many login attempts')
        # The Supabase gateway returns 401 for a revoked/wrong publishable key.
        # Credential mistakes from Auth itself use 400. Do not blame the user
        # for a server configuration failure.
        if response.status_code == 401:
            raise SupabaseError(503, 'Authentication service unavailable')
        if response.status_code >= 500:
            raise SupabaseError(502, 'Authentication service unavailable')
        if response.status_code >= 400:
            raise SupabaseError(401, 'Email ou mot de passe incorrect, ou compte non confirmé.')
        payload = response.json()
        if not payload.get('access_token') or not payload.get('refresh_token'):
            raise SupabaseError(502, 'Authentication service unavailable')
        return {key: payload[key] for key in ('access_token', 'refresh_token')}

    async def resend_signup_confirmation(self, email: str, redirect_to: str) -> None:
        response = await self.client.post(
            f"{self.url}/auth/v1/resend",
            params={"redirect_to": redirect_to},
            json={"type": "signup", "email": email},
            headers={"apikey": self.publishable_key, "Content-Type": "application/json"},
        )
        if response.status_code == 429:
            raise SupabaseError(429, "Confirmation rate limit")
        if response.status_code >= 400:
            # Do not report accepted after a provider rejection or expose its
            # response body (which can include authentication/account details).
            raise SupabaseError(503, "Confirmation provider rejected request")
