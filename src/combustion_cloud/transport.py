"""Bounded JSON transport with safe errors and explicit aiohttp session ownership."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from typing import Any

import aiohttp

from .exceptions import (
    ApiError,
    AuthenticationError,
    ClientClosedError,
    ConnectionError,
    PermissionDeniedError,
    ProtocolError,
    RateLimitError,
)

MAX_RESPONSE_BYTES = 5 * 1024 * 1024


def http_error(status: int, retry_after: str | None = None) -> ApiError | AuthenticationError:
    """Map HTTP errors without exposing server text or authenticated request URLs."""
    if status == 401:
        return AuthenticationError("The service rejected the account session")
    if status == 403:
        return PermissionDeniedError(status)
    if status == 429:
        seconds = None
        try:
            value = float(retry_after) if retry_after is not None else None
            if value is not None and math.isfinite(value) and value >= 0:
                seconds = value
        except ValueError:
            pass
        return RateLimitError(seconds)
    return ApiError(status)


class Transport:
    """Own an optional session; never modify or close a supplied shared session."""

    def __init__(self, session: aiohttp.ClientSession | None, timeout: float) -> None:
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be positive and finite")
        self._session = session
        self._owns_session = session is None
        self.timeout = aiohttp.ClientTimeout(total=timeout)
        self.closed = False

    @property
    def session(self) -> aiohttp.ClientSession:
        """Lazily create a session inside the consumer's event loop."""
        if self.closed:
            raise ClientClosedError("The client is closed")
        if self._session is None:
            self._session = aiohttp.ClientSession(timeout=self.timeout, trust_env=False)
        if self._session.closed:
            raise ClientClosedError("The HTTP session is closed")
        return self._session

    async def close(self) -> None:
        """Close only resources owned by this transport."""
        self.closed = True
        if self._owns_session and self._session is not None:
            await self._session.close()

    async def json(self, method: str, url: str, **kwargs: Any) -> Mapping[str, Any]:
        """Fetch one JSON object without redirects or unlimited response buffering."""
        try:
            async with self.session.request(
                method,
                url,
                allow_redirects=False,
                timeout=self.timeout,
                **kwargs,
            ) as response:
                if not 200 <= response.status < 300:
                    raise http_error(response.status, response.headers.get("Retry-After"))
                body = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    body.extend(chunk)
                    if len(body) > MAX_RESPONSE_BYTES:
                        raise ProtocolError("Response exceeded the size limit")
                try:
                    result = json.loads(body)
                except (ValueError, UnicodeDecodeError):
                    raise ProtocolError("The service returned invalid JSON") from None
                if not isinstance(result, dict):
                    raise ProtocolError("Expected a JSON object")
                return result
        except (aiohttp.ClientError, TimeoutError):
            raise ConnectionError("Cloud HTTP request failed") from None
