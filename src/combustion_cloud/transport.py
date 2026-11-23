"""Bounded JSON transport with safe errors and explicit aiohttp session ownership."""

from __future__ import annotations

import json
import logging
import math
import re
from collections.abc import Mapping
from typing import Any

import aiohttp

from .exceptions import (
    ApiError,
    AuthenticationError,
    ClientClosedError,
    CloudConnectionError,
    CombustionCloudError,
    PermissionDeniedError,
    ProtocolError,
    RateLimitError,
)

_LOGGER = logging.getLogger(__name__)

MAX_RESPONSE_BYTES = 5 * 1024 * 1024
MAX_ERROR_BYTES = 64 * 1024
_ERROR_CODE = re.compile(r"[A-Z]+(?:_[A-Z]+)+")


def http_error(
    status: int, retry_after: str | None = None, code: str | None = None
) -> ApiError | AuthenticationError:
    """Map HTTP errors without exposing server text or authenticated request URLs."""
    if status == 401:
        return AuthenticationError("The service rejected the account session")
    if status == 403:
        return PermissionDeniedError(status, code)
    if status == 429:
        seconds = None
        try:
            value = float(retry_after) if retry_after is not None else None
            if value is not None and math.isfinite(value) and value >= 0:
                seconds = value
        except ValueError:
            pass
        return RateLimitError(seconds, code=code)
    return ApiError(status, code)


def google_error_code(body: bytes) -> str | None:
    """Extract a machine-readable Google API error code, and nothing else, from an error body.

    Firebase puts its code at the start of the message. Errors raised before reaching
    Firebase, such as a rejected API key, have a prose message and a reason in the details.
    """
    try:
        error = json.loads(body)["error"]
        message = error.get("message")
        if isinstance(message, str):
            code = message.split(" ", 1)[0]
            if _ERROR_CODE.fullmatch(code):
                return code
        for detail in error.get("details") or ():
            reason = detail.get("reason")
            if isinstance(reason, str) and _ERROR_CODE.fullmatch(reason):
                return reason
    except (ValueError, LookupError, TypeError, AttributeError):
        pass
    return None


class Transport:
    """Own an optional session; never modify or close a supplied shared session."""

    def __init__(self, session: aiohttp.ClientSession | None, timeout: float) -> None:
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be positive and finite")
        self._session = session
        self._owns_session = session is None
        self.timeout = aiohttp.ClientTimeout(total=timeout)
        self.timeout_seconds = timeout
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

    async def json(
        self, method: str, url: str, *, error_codes: bool = False, **kwargs: Any
    ) -> Mapping[str, Any]:
        """Fetch one JSON object without redirects or unlimited response buffering.

        ``error_codes`` reads Google API error codes from failed responses. A request
        interrupted by closing the client raises only ``ClientClosedError``.
        """
        try:
            return await self._json(method, url, error_codes, kwargs)
        except CombustionCloudError as error:
            if self.closed:
                raise ClientClosedError("The client is closed") from None
            # Neither the method nor these messages identify an account or device.
            _LOGGER.debug("%s request failed: %s: %s", method, type(error).__name__, error)
            raise

    async def _json(
        self, method: str, url: str, error_codes: bool, kwargs: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        try:
            async with self.session.request(
                method,
                url,
                allow_redirects=False,
                timeout=self.timeout,
                **kwargs,
            ) as response:
                if not 200 <= response.status < 300:
                    code = None
                    if error_codes:
                        try:
                            code = google_error_code(await _read(response, MAX_ERROR_BYTES))
                        except ProtocolError:
                            pass  # The status still describes the failure.
                    raise http_error(response.status, response.headers.get("Retry-After"), code)
                body = await _read(response, MAX_RESPONSE_BYTES)
                try:
                    result = json.loads(body)
                except (ValueError, RecursionError):
                    raise ProtocolError("The service returned invalid JSON") from None
                if not isinstance(result, dict):
                    raise ProtocolError("Expected a JSON object")
                return result
        except (aiohttp.ClientError, TimeoutError) as error:
            # The type separates DNS, TLS, refusal and timeouts; the text can hold URLs.
            raise CloudConnectionError(
                f"Cloud HTTP request failed: {type(error).__name__}"
            ) from None


async def _read(response: aiohttp.ClientResponse, limit: int) -> bytes:
    body = bytearray()
    async for chunk in response.content.iter_chunked(65536):
        body.extend(chunk)
        if len(body) > limit:
            raise ProtocolError("Response exceeded the size limit")
    return bytes(body)
