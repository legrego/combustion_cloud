"""Firebase account sessions, expiry and coordinated token refresh."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from .exceptions import ApiError, AuthenticationError, ProtocolError
from .transport import Transport

# Public project identifier extracted from the official Android application's resources.
# This is not a user credential and grants no access without an authenticated account.
DEFAULT_API_KEY = "AIzaSyDHhbh22H3TyA6v7_Y14q-Fib5mLKaiq6U"
IDENTITY_URL = "https://identitytoolkit.googleapis.com/v1/accounts:"
REFRESH_URL = "https://securetoken.googleapis.com/v1/token"


@dataclass(frozen=True, slots=True)
class AuthTokens:
    """Sensitive session state. All fields are omitted from repr and never logged.

    A consumer may persist only refresh_token, then call client.resume() after a
    restart. Storage and encryption belong to the consumer (e.g. HA config entries).
    """

    uid: str = field(repr=False)
    id_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    expires_at: datetime = field(repr=False)


TokenCallback = Callable[[AuthTokens], None]


class Auth:
    """Keep refreshes single-flight across concurrent requests and the live stream."""

    def __init__(
        self,
        transport: Transport,
        api_key: str,
        on_token_update: TokenCallback | None,
    ) -> None:
        if not api_key:
            raise ValueError("api_key must not be empty")
        self.transport = transport
        self.api_key = api_key
        self.callback = on_token_update
        self.tokens: AuthTokens | None = None
        self._lock = asyncio.Lock()

    def _accept(self, data: Mapping[str, Any], *, refresh: bool) -> AuthTokens:
        keys = (
            ("user_id", "id_token", "refresh_token", "expires_in")
            if refresh
            else (
                "localId",
                "idToken",
                "refreshToken",
                "expiresIn",
            )
        )
        uid, access, renewal, expiry = (data.get(key) for key in keys)
        if not all(isinstance(value, str) and value for value in (uid, access, renewal)):
            raise ProtocolError("Authentication response is missing session fields")
        try:
            if not isinstance(expiry, (str, int, float)) or isinstance(expiry, bool):
                raise ValueError
            seconds = float(expiry)
            if not math.isfinite(seconds) or not 60 < seconds <= 86400:
                raise ValueError
        except (TypeError, ValueError):
            raise ProtocolError("Invalid authentication token lifetime") from None
        # Explicit isinstance checks keep the public state fully typed.
        assert isinstance(uid, str) and isinstance(access, str) and isinstance(renewal, str)
        tokens = AuthTokens(uid, access, renewal, datetime.now(UTC) + timedelta(seconds=seconds))
        if self.tokens is not None and self.tokens.uid != uid:
            raise AuthenticationError("Refreshed session belongs to another account")
        self.tokens = tokens
        if self.callback is not None:
            self.callback(tokens)
        return tokens

    async def _request(self, url: str, **kwargs: Any) -> Mapping[str, Any]:
        try:
            return await self.transport.json("POST", url, params={"key": self.api_key}, **kwargs)
        except ApiError as error:
            # Firebase maps invalid credentials/refresh tokens to HTTP 400. Do not
            # include its raw response, which can contain account identifiers.
            if error.status == 400:
                raise AuthenticationError(
                    "Account credentials or refresh token were rejected"
                ) from None
            raise

    async def login(self, email: str, password: str) -> AuthTokens:
        """Sign in with a Combustion account; do not retain the password."""
        if not email or not password:
            raise ValueError("email and password must not be empty")
        async with self._lock:
            data = await self._request(
                IDENTITY_URL + "signInWithPassword",
                json={"email": email, "password": password, "returnSecureToken": True},
            )
            return self._accept(data, refresh=False)

    async def resume(self, refresh_token: str) -> AuthTokens:
        """Restore a persisted session without requesting the user's password again."""
        if not refresh_token:
            raise ValueError("refresh_token must not be empty")
        async with self._lock:
            return await self._refresh(refresh_token)

    async def _refresh(self, refresh_token: str) -> AuthTokens:
        data = await self._request(
            REFRESH_URL,
            data={"grant_type": "refresh_token", "refresh_token": refresh_token},
        )
        return self._accept(data, refresh=True)

    async def token(self, *, rejected: AuthTokens | None = None) -> AuthTokens:
        """Return a usable session, refreshing expiring or specifically rejected state."""
        async with self._lock:
            tokens = self.tokens
            if tokens is None:
                raise AuthenticationError("Sign in or resume an account session first")
            expiring = tokens.expires_at <= datetime.now(UTC) + timedelta(seconds=60)
            if expiring or rejected is tokens:
                return await self._refresh(tokens.refresh_token)
            return tokens

    async def refresh(self) -> AuthTokens:
        """Explicitly renew credentials, with the same concurrency protection."""
        tokens = self.tokens
        if tokens is None:
            raise AuthenticationError("Sign in or resume an account session first")
        return await self.token(rejected=tokens)
