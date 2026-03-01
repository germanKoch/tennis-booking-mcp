"""Tallanto v4_client API client for T14 tennis club.

Uses httpx sync client with asyncio.to_thread() because the async TLS
handshake times out on certain server configurations (Hetzner → Tallanto).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging

import httpx

logger = logging.getLogger(__name__)

# T14 school server token (from app configuration.js)
DEFAULT_SERVER_TOKEN = "e0a851d86f3641501c19f2c4337f5f3f"


class TallantoError(Exception):
    """Base error for Tallanto API issues."""


class TallantoAuthError(TallantoError):
    """Authentication failed."""


class TallantoClient:
    """Client for Tallanto v4_client REST API.

    The T14 app uses a custom Tallanto client API (v4_client), not the
    standard SugarCRM v4.1 admin API.  Auth is email + SHA1(password),
    returning a token that is combined with a per-school server token
    and sent as an X-Auth-Token header.

    Uses sync httpx under the hood (via asyncio.to_thread) because the
    async TLS handshake times out on Hetzner → Tallanto connections.
    """

    def __init__(
        self,
        base_url: str,
        username: str,
        password: str,
        server_token: str = DEFAULT_SERVER_TOKEN,
    ) -> None:
        self.base_url = base_url
        self.username = username
        self.password = password
        self.server_token = server_token
        self._auth_token: str | None = None
        self._client_id: str | None = None
        self._http = httpx.Client(timeout=30)

    def _password_hash(self) -> str:
        """SHA1-hash the password (matching the mobile app's sha1.hash())."""
        return hashlib.sha1(self.password.encode()).hexdigest()

    async def _ensure_auth(self) -> None:
        if self._auth_token:
            return
        await self.login()

    async def login(self) -> None:
        """Authenticate and store the auth token."""
        try:
            resp = await self._raw_request(
                "login",
                {
                    "client_auth": {
                        "email": self.username,
                        "password": self._password_hash(),
                    },
                    "application": "mobile",
                },
            )
        except TallantoError as e:
            raise TallantoAuthError(f"Login failed: {e}") from e

        token = resp.get("token") if isinstance(resp, dict) else None
        if not token:
            err = resp.get("name", "Unknown error") if isinstance(resp, dict) else resp
            raise TallantoAuthError(f"Login failed: {err}")

        self._auth_token = f"{token}.{self.server_token}"
        self._client_id = resp.get("clientId")
        logger.info("Authenticated as %s (clientId=%s)", self.username, self._client_id)

    # ------------------------------------------------------------------
    # Low-level transport
    # ------------------------------------------------------------------

    def _sync_post(
        self, method: str, rest_data: dict, use_auth: bool = False
    ) -> httpx.Response:
        """Perform a synchronous POST (called via asyncio.to_thread)."""
        headers: dict[str, str] = {}
        if use_auth and self._auth_token:
            headers["X-Auth-Token"] = self._auth_token

        return self._http.post(
            self.base_url,
            data={
                "method": method,
                "input_type": "json",
                "response_type": "json",
                "rest_data": json.dumps(rest_data),
            },
            headers=headers,
        )

    async def _raw_request(
        self, method: str, rest_data: dict, use_auth: bool = False
    ) -> dict | list:
        resp = await asyncio.to_thread(
            self._sync_post, method, rest_data, use_auth
        )

        # Try to parse JSON even on error responses (API returns errors as JSON)
        try:
            result = resp.json()
        except Exception:
            resp.raise_for_status()
            raise TallantoError(f"Unexpected response: {resp.text[:200]}")

        # Check for auth-related errors in the response body
        if isinstance(result, dict):
            err_name = result.get("name", "")
            if err_name in ("Invalid Token", "Unauthorized"):
                self._auth_token = None
                raise TallantoAuthError("Token expired or invalid")
            # Login failure returns {"name": "error text"} with 400 status
            if resp.status_code >= 400 and err_name:
                raise TallantoError(f"API error: {err_name}")

        # For non-JSON error responses
        if resp.status_code >= 500:
            resp.raise_for_status()

        return result

    async def _request(self, method: str, rest_data: dict) -> dict | list:
        """Authenticated request with automatic re-login on token expiry."""
        await self._ensure_auth()
        try:
            return await self._raw_request(method, rest_data, use_auth=True)
        except TallantoAuthError:
            await self.login()
            return await self._raw_request(method, rest_data, use_auth=True)

    # ------------------------------------------------------------------
    # Public API methods
    # ------------------------------------------------------------------

    async def list_classes(self, start: str, end: str) -> list[dict]:
        """Schedule for a date range.  Works with or without auth.

        When authenticated, each item includes `most_class_contacts_status`
        showing whether the current user is already registered.

        Args:
            start: YYYY-MM-DD
            end:   YYYY-MM-DD

        Returns list of dicts with keys:
            id, name, date_start, date_finish, status, cost,
            subject_name, number_seats, remaining_seats,
            most_class_employees, filial, audience, ...
        """
        # Try to auth first for richer data, but don't fail if it errors
        try:
            await self._ensure_auth()
        except TallantoAuthError:
            logger.warning("Auth failed for list_classes, proceeding without auth")

        result = await self._raw_request(
            "list_classes",
            {"start": start, "end": end, "return_calendar_hidden": False},
            use_auth=bool(self._auth_token),
        )
        return result if isinstance(result, list) else []

    async def get_class(self, class_id: str) -> dict:
        """Full details for a single class."""
        result = await self._request("get_class", {"id": class_id})
        if isinstance(result, dict):
            return result
        raise TallantoError(f"Class {class_id} not found")

    async def registration_to_class(
        self, class_id: str, abonement_id: str = ""
    ) -> dict:
        """Book a class. Returns updated class record."""
        result = await self._request(
            "registration_to_class",
            {"id": class_id, "abonementId": abonement_id},
        )
        if isinstance(result, dict):
            return result
        raise TallantoError("Booking failed: unexpected response")

    async def de_registration_to_class(self, class_id: str) -> dict:
        """Cancel a class registration. Returns updated class record."""
        result = await self._request(
            "de_registration_to_class",
            {"id": class_id},
        )
        if isinstance(result, dict):
            return result
        raise TallantoError("Cancellation failed: unexpected response")

    async def list_my_classes(self) -> list[dict]:
        """Current user's registered classes."""
        result = await self._request("list_my_classes", {})
        return result if isinstance(result, list) else []

    async def list_abonements(self) -> list[dict]:
        """Current user's subscriptions (abonements)."""
        result = await self._request("list_abonements", {})
        return result if isinstance(result, list) else []

    async def close(self) -> None:
        self._http.close()