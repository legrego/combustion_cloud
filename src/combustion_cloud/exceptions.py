"""Stable exception types, independent of aiohttp and Home Assistant."""


class CombustionCloudError(Exception):
    """Base error. Messages never include request URLs, tokens or response bodies."""


class AuthenticationError(CombustionCloudError):
    """Credentials are missing, invalid, expired or revoked; sign-in is required."""


class CloudConnectionError(CombustionCloudError):
    """The service could not be reached or the connection was interrupted.

    Deliberately not named ``ConnectionError``: importing it must not shadow the builtin.
    """


class ProtocolError(CombustionCloudError):
    """The service returned an unexpected or invalid payload."""


class ClientClosedError(CombustionCloudError):
    """An operation was attempted on, or interrupted by, a closed client."""


class ApiError(CombustionCloudError):
    """An HTTP error with a status code but no potentially sensitive server text.

    ``code`` is a machine-readable identifier such as ``API_KEY_INVALID``, when the
    authentication service supplied one.
    """

    def __init__(self, status: int, code: str | None = None) -> None:
        self.status = status
        self.code = code
        detail = f" ({code})" if code else ""
        super().__init__(f"Cloud service returned HTTP {status}{detail}")


class PermissionDeniedError(ApiError):
    """The service denied access to this account or resource."""


class RateLimitError(ApiError):
    """The caller should wait before retrying; retry_after is seconds, if provided."""

    def __init__(
        self,
        retry_after: float | None = None,
        *,
        status: int = 429,
        code: str | None = None,
    ) -> None:
        self.retry_after = retry_after
        super().__init__(status, code)
