"""Firebase account sessions, expiry and coordinated token refresh."""

from __future__ import annotations

import asyncio
import inspect
import logging
import math
import traceback
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from .exceptions import (
    ApiError,
    AuthenticationError,
    ClientClosedError,
    CombustionCloudError,
    ProtocolError,
    RateLimitError,
)
from .transport import Transport

_LOGGER = logging.getLogger(__name__)

# Public project identifier extracted from the official Android application's resources.
# This is not a user credential and grants no access without an authenticated account.
DEFAULT_API_KEY = "AIzaSyDHhbh22H3TyA6v7_Y14q-Fib5mLKaiq6U"
IDENTITY_URL = "https://identitytoolkit.googleapis.com/v1/accounts:"
REFRESH_URL = "https://securetoken.googleapis.com/v1/token"

# Firebase reports these, and unrelated failures such as a rejected API key, as HTTP 400.
# Only these mean that the user has to sign in again.
REJECTED_CODES = frozenset(
    {
        "CREDENTIAL_TOO_OLD_LOGIN_AGAIN",
        "EMAIL_NOT_FOUND",
        "INVALID_EMAIL",
        "INVALID_LOGIN_CREDENTIALS",
        "INVALID_PASSWORD",
        "INVALID_REFRESH_TOKEN",
        "MISSING_PASSWORD",
        "MISSING_REFRESH_TOKEN",
        "PROJECT_NUMBER_MISMATCH",
        "TOKEN_EXPIRED",
        "USER_DISABLED",
        "USER_NOT_FOUND",
    }
)
THROTTLED_CODES = frozenset({"QUOTA_EXCEEDED", "TOO_MANY_ATTEMPTS_TRY_LATER"})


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
        if inspect.iscoroutinefunction(on_token_update):
            raise TypeError("on_token_update must be a synchronous function")
        self.transport = transport
        self.api_key = api_key
        self.callback: Callable[[AuthTokens], object] | None = on_token_update
        self.tokens: AuthTokens | None = None
        self.closed = False
        self._lock = asyncio.Lock()
        # Failed refreshes are shared with the callers that were waiting for them.
        self._failures = 0
        self._last_failure: CombustionCloudError | None = None
        self._rejected: AuthTokens | None = None

    def close(self) -> None:
        """Forget the session. Work already in flight can no longer restore it."""
        self.closed = True
        self.tokens = None
        self._rejected = None
        self._last_failure = None

    def _check_open(self) -> None:
        if self.closed:
            raise ClientClosedError("The client is closed")

    def _accept(self, data: Mapping[str, Any], *, refresh: bool) -> AuthTokens:
        self._check_open()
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
        self._rejected = None
        self._notify(tokens)
        return tokens

    def _notify(self, tokens: AuthTokens) -> None:
        """Tell the consumer. A broken callback must not end the session or the stream."""
        if self.callback is None:
            return
        try:
            result = self.callback(tokens)
        except Exception as error:
            # The exception's text, and any it was raised from, can quote the tokens.
            _LOGGER.error(
                "Error in token update callback: %s\n%s",
                type(error).__name__,
                "".join(traceback.format_tb(error.__traceback__)).rstrip(),
            )
            return
        if inspect.iscoroutine(result):  # Such as from a lambda that wraps an async function.
            result.close()
            _LOGGER.error("Token update callback returned a coroutine, which was not run")

    async def _request(self, url: str, **kwargs: Any) -> Mapping[str, Any]:
        try:
            return await self.transport.json(
                "POST", url, params={"key": self.api_key}, error_codes=True, **kwargs
            )
        except ApiError as error:
            # The code is all that is kept of the response, which can contain identifiers.
            if error.status == 400 and error.code in REJECTED_CODES:
                raise AuthenticationError(
                    f"Account credentials or refresh token were rejected ({error.code})"
                ) from None
            if error.status == 400 and error.code in THROTTLED_CODES:
                raise RateLimitError(status=400, code=error.code) from None
            raise

    async def login(self, email: str, password: str) -> AuthTokens:
        """Sign in with a Combustion account; do not retain the password."""
        if not email or not password:
            raise ValueError("email and password must not be empty")
        async with self._lock:
            self._check_open()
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
            self._check_open()
            return await self._refresh(refresh_token)

    async def _refresh(self, refresh_token: str) -> AuthTokens:
        data = await self._request(
            REFRESH_URL,
            data={"grant_type": "refresh_token", "refresh_token": refresh_token},
        )
        return self._accept(data, refresh=True)

    async def token(self, *, rejected: AuthTokens | None = None) -> AuthTokens:
        """Return a usable session, refreshing expiring or specifically rejected state.

        Callers that wait for a refresh share its outcome, so an outage costs one attempt
        rather than one per caller. A cancelled refresh is taken over by the next caller.
        """
        failures = self._failures
        async with self._lock:
            self._check_open()
            tokens = self.tokens
            if tokens is None:
                raise AuthenticationError("Sign in or resume an account session first")
            expiring = tokens.expires_at <= datetime.now(UTC) + timedelta(seconds=60)
            if not expiring and rejected is not tokens:
                return tokens
            if self._rejected is tokens:
                raise AuthenticationError("The account session was revoked; sign in again")
            if self._failures != failures and self._last_failure is not None:
                raise self._last_failure
            try:
                return await self._refresh(tokens.refresh_token)
            except CombustionCloudError as error:
                self._failures += 1
                self._last_failure = error
                if isinstance(error, AuthenticationError):
                    self._rejected = tokens
                raise

    async def refresh(self) -> AuthTokens:
        """Explicitly renew credentials, with the same concurrency protection."""
        tokens = self.tokens
        if tokens is None:
            raise AuthenticationError("Sign in or resume an account session first")
        return await self.token(rejected=tokens)
