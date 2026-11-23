"""Stable exception types, independent of aiohttp and Home Assistant."""


class CombustionCloudError(Exception):
    """Base error. Messages never include request URLs, tokens or response bodies."""


class AuthenticationError(CombustionCloudError):
    """Credentials are missing, invalid, expired or revoked; sign-in is required."""


class ConnectionError(CombustionCloudError):
    """The service could not be reached or the connection was interrupted."""


class ProtocolError(CombustionCloudError):
    """The service returned an unexpected or invalid payload."""


class ClientClosedError(CombustionCloudError):
    """An operation was attempted after closing the client."""


class ApiError(CombustionCloudError):
    """An HTTP error with a status code but no potentially sensitive server text."""

    def __init__(self, status: int) -> None:
        self.status = status
        super().__init__(f"Cloud service returned HTTP {status}")


class PermissionDeniedError(ApiError):
    """The service denied access to this account or resource."""


class RateLimitError(ApiError):
    """The caller should wait before retrying; retry_after is seconds, if provided."""

    def __init__(self, retry_after: float | None = None) -> None:
        self.retry_after = retry_after
        super().__init__(429)
