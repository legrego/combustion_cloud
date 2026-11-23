"""Read-only HTTP and WebSocket client for Combustion MeatNet Cloud."""

from __future__ import annotations

import asyncio
import json
import logging
import random
from collections.abc import AsyncGenerator, Mapping
from contextlib import aclosing
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any, cast
from urllib.parse import quote, urlencode

import aiohttp

from .auth import DEFAULT_API_KEY, Auth, AuthTokens, TokenCallback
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
from .frozen import FrozenDict, freeze
from .models import (
    STATUS_EVENTS,
    UNKNOWN_PRODUCT,
    Account,
    CloudEvent,
    Connected,
    DeviceIdentity,
    DeviceStatus,
    Disconnected,
    SessionPage,
    Snapshot,
    StreamEvent,
    canonical_serial,
)
from .transport import MAX_RESPONSE_BYTES, Transport, http_error

_LOGGER = logging.getLogger(__name__)

API_URL = "https://data-api.combustion.inc"
WS_URL = "wss://data-ws.combustion.inc/"

INITIAL_BACKOFF = 1.0
MAX_BACKOFF = 60.0
STABLE_SECONDS = 60.0
"""How long a connection must last before the next interruption starts backing off afresh."""
SNAPSHOT_CONCURRENCY = 4
RETRYABLE_STATUSES = frozenset({408, 425, 429})
"""HTTP statuses below 500 that the stream retries."""


class CombustionCloudClient:
    """Async, read-only client with one optional live stream per instance.

    Pass Home Assistant's shared aiohttp session or allow the client to own one.
    Closing the client closes its active stream but never a supplied session.
    No task is started until the caller iterates events().
    """

    def __init__(
        self,
        session: aiohttp.ClientSession | None = None,
        *,
        timeout: float = 20,
        api_key: str = DEFAULT_API_KEY,
        on_token_update: TokenCallback | None = None,
    ) -> None:
        self._transport = Transport(session, timeout)
        self._auth = Auth(self._transport, api_key, on_token_update)
        self._socket: aiohttp.ClientWebSocketResponse | None = None
        self._handshake: asyncio.Timeout | None = None
        self._warned_unreadable = False
        self._connection_id: str | None = None
        self._listening = False
        self._closed = asyncio.Event()

    @property
    def tokens(self) -> AuthTokens | None:
        """Current sensitive tokens, for explicit consumer-owned secure persistence."""
        return self._auth.tokens

    def _check_open(self) -> None:
        if self._closed.is_set():
            raise ClientClosedError("The client is closed")

    async def __aenter__(self) -> CombustionCloudClient:
        self._check_open()
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.close()

    async def close(self) -> None:
        """Stop reconnect waits, handshakes and the current socket; close only owned resources.

        Operations still in flight raise ClientClosedError, and can no longer restore the
        session or call on_token_update. A stream being iterated ends normally.
        """
        self._closed.set()
        self._auth.close()
        self._connection_id = None
        if self._handshake is not None and not self._handshake.expired():
            self._handshake.reschedule(asyncio.get_running_loop().time())
        try:
            if self._socket is not None:
                await self._socket.close()
        finally:
            await self._transport.close()

    async def login(self, email: str, password: str) -> AuthTokens:
        """Sign in using a Combustion email/password account, not a store account."""
        self._check_open()
        return await self._auth.login(email, password)

    async def resume(self, refresh_token: str) -> AuthTokens:
        """Restore a session using only a previously persisted refresh token."""
        self._check_open()
        return await self._auth.resume(refresh_token)

    async def refresh(self) -> AuthTokens:
        """Explicitly refresh the account session; ordinary operations do this as needed."""
        self._check_open()
        return await self._auth.refresh()

    async def _get(
        self,
        path: str,
        *,
        params: Mapping[str, str | int] | None = None,
    ) -> Mapping[str, Any]:
        self._check_open()
        for attempt in range(2):
            tokens = await self._auth.token()
            headers = {"Authorization": f"Bearer {tokens.id_token}", "Accept": "application/json"}
            if self._connection_id is not None:
                headers["CI-WebSocket-Id"] = self._connection_id
            try:
                return await self._transport.json(
                    "GET",
                    API_URL + path,
                    params=params,
                    headers=headers,
                )
            except AuthenticationError:
                if attempt:
                    raise
                await self._auth.token(rejected=tokens)
        raise AssertionError("Unreachable")  # pragma: no cover

    async def get_account(self) -> Account:
        """Discover currently linked device identities and account preferences."""
        self._check_open()
        tokens = await self._auth.token()
        data = await self._get(f"/v1/user_preferences/{quote(tokens.uid, safe='')}")
        return Account.from_data(data, tokens.uid)

    async def get_snapshot(self) -> Snapshot:
        """Read the account and every linked device's status, tolerating per-device failures.

        Call this on each Connected event. A device that can't be read is reported in
        ``errors`` without hiding the others. Failing to read the account itself raises, as do
        AuthenticationError and ClientClosedError at any point.
        """
        account = await self.get_account()
        limit = asyncio.Semaphore(SNAPSHOT_CONCURRENCY)

        async def read(identity: DeviceIdentity) -> DeviceStatus | CombustionCloudError:
            async with limit:
                try:
                    return await self.get_status(identity)
                except CombustionCloudError as error:
                    return error

        results = await asyncio.gather(*(read(identity) for identity in account.devices))
        statuses: dict[DeviceIdentity, DeviceStatus] = {}
        errors: dict[DeviceIdentity, CombustionCloudError] = {}
        for identity, result in zip(account.devices, results, strict=True):
            if isinstance(result, DeviceStatus):
                statuses[identity] = result
            elif isinstance(result, (AuthenticationError, ClientClosedError)):
                raise result
            else:
                errors[identity] = result
        return Snapshot(account, MappingProxyType(statuses), MappingProxyType(errors))

    async def _device_path(self, serial_number: str) -> str:
        self._check_open()
        if not serial_number:
            raise ValueError("serial_number must not be empty")
        tokens = await self._auth.token()
        return f"/v1/users/{quote(tokens.uid, safe='')}/devices/{quote(serial_number, safe='')}"

    async def get_status(self, device: DeviceIdentity | str) -> DeviceStatus:
        """Read the latest stored status; callers must separately check sample freshness.

        Accepts an identity or a serial number. Probe serials may use either letter case.
        """
        serial_number = _serial_number(device)
        default_type = device.product_type if isinstance(device, DeviceIdentity) else None
        path = await self._device_path(serial_number)
        data = await self._get(path + "/status")
        status = DeviceStatus.from_data(data, default_type=default_type or UNKNOWN_PRODUCT)
        if status.identity.serial_number != serial_number:
            raise ProtocolError("Status response has an unexpected device serial number")
        if default_type not in (None, UNKNOWN_PRODUCT, status.identity.product_type):
            raise ProtocolError("Status response has an unexpected device type")
        return status

    async def get_preferences(self, device: DeviceIdentity | str) -> Mapping[str, Any]:
        """Read immutable device metadata and preferences without changing them."""
        path = await self._device_path(_serial_number(device))
        return cast(FrozenDict, freeze(await self._get(path + "/preferences")))

    async def get_sessions(
        self,
        *,
        page: int = 1,
        page_size: int = 20,
        include_archived: bool = False,
        device_type: int | None = None,
    ) -> SessionPage:
        """Read one page of cook metadata; pagination stays under the caller's control."""
        self._check_open()
        if (
            type(page) is not int
            or type(page_size) is not int
            or page < 1
            or not 1 <= page_size <= 100
        ):
            raise ValueError("page must be positive and page_size must be 1–100")
        tokens = await self._auth.token()
        params: dict[str, str | int] = {
            "uid": tokens.uid,
            "page": page,
            "page_size": page_size,
            "include_archived": str(include_archived).lower(),
        }
        if device_type is not None:
            params["device_type"] = device_type
        return SessionPage.from_data(await self._get("/v1/sessions", params=params))

    async def _connect(self, tokens: AuthTokens) -> aiohttp.ClientWebSocketResponse:
        """Open a socket within the client's timeout. close() interrupts the handshake."""
        url = WS_URL + "?" + urlencode({"token": tokens.id_token})
        try:
            async with asyncio.timeout(self._transport.timeout_seconds) as self._handshake:
                return await self._transport.session.ws_connect(
                    url,
                    heartbeat=20,
                    max_msg_size=MAX_RESPONSE_BYTES,
                    timeout=aiohttp.ClientWSTimeout(ws_close=5),
                )
        except aiohttp.WSServerHandshakeError as error:
            raise http_error(
                error.status, error.headers.get("Retry-After") if error.headers else None
            ) from None
        except (aiohttp.ClientError, TimeoutError) as error:
            raise CloudConnectionError(
                f"Cloud WebSocket connection failed: {type(error).__name__}"
            ) from None
        finally:
            self._handshake = None

    def _decode(self, message: aiohttp.WSMessage) -> CloudEvent | None:
        """Decode a message, skipping unreadable ones rather than ending the stream."""
        try:
            if message.type != aiohttp.WSMsgType.TEXT:
                raise ProtocolError(f"Unexpected {message.type.name} WebSocket message")
            try:
                data = json.loads(message.data)
            except (ValueError, RecursionError):
                raise ProtocolError("Invalid WebSocket JSON") from None
            if not isinstance(data, dict):
                raise ProtocolError("Expected a WebSocket JSON object")
            connection_id = data.get("connectionId")
            if isinstance(connection_id, str):
                self._connection_id = connection_id
            event = CloudEvent.from_data(data)
        except ProtocolError as error:
            self._log_unreadable(str(error))
            return None
        if event.type in STATUS_EVENTS and event.status is None:
            self._log_unreadable(f"No usable status in {event.type}")
        return event

    def _log_unreadable(self, reason: str) -> None:
        # Once at a level users see, since a service change can make this constant.
        level = logging.DEBUG if self._warned_unreadable else logging.WARNING
        self._warned_unreadable = True
        _LOGGER.log(level, "Unreadable cloud message: %s", reason)

    async def _messages(self, tokens: AuthTokens) -> AsyncGenerator[Connected | CloudEvent, None]:
        """Consume one connection, rotating it before its authentication expires."""
        socket = await self._connect(tokens)
        try:
            if self._closed.is_set():
                return
            self._socket = socket
            yield Connected(datetime.now(UTC))
            while not self._closed.is_set():
                lifetime = (tokens.expires_at - datetime.now(UTC)).total_seconds() - 30
                if lifetime <= 0:
                    return
                try:
                    message = await socket.receive(timeout=lifetime)
                except TimeoutError:
                    return
                if message.type == aiohttp.WSMsgType.ERROR:
                    raise CloudConnectionError("Cloud WebSocket was interrupted")
                if message.type in (
                    aiohttp.WSMsgType.CLOSE,
                    aiohttp.WSMsgType.CLOSED,
                    aiohttp.WSMsgType.CLOSING,
                ):
                    if self._closed.is_set():
                        return
                    raise CloudConnectionError(f"Cloud WebSocket closed ({socket.close_code})")
                if (event := self._decode(message)) is not None:
                    yield event
        except aiohttp.ClientError as error:
            raise CloudConnectionError(
                f"Cloud WebSocket was interrupted: {type(error).__name__}"
            ) from None
        finally:
            self._socket = None
            self._connection_id = None
            await socket.close()

    async def _wait(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._closed.wait(), timeout=seconds)
        except TimeoutError:
            pass

    async def _authenticated_messages(self) -> AsyncGenerator[Connected | CloudEvent, None]:
        """Retry a rejected socket once with refreshed credentials.

        Gateways can reject an expired query token with either 401 or 403.
        """
        tokens = await self._auth.token()
        for attempt in range(2):
            try:
                async with aclosing(self._messages(tokens)) as messages:
                    async for event in messages:
                        yield event
                return
            except (AuthenticationError, PermissionDeniedError):
                if attempt:
                    raise
            tokens = await self._auth.token(rejected=tokens)

    async def events(self, *, reconnect: bool = True) -> AsyncGenerator[StreamEvent, None]:
        """Yield server messages along with Connected and Disconnected events.

        On each Connected event, call get_snapshot() to bootstrap/reconcile state; no
        initial WebSocket snapshot is assumed. Network, server, rate-limit and malformed
        token responses reconnect with bounded exponential backoff and jitter. Unreadable
        messages are logged and skipped. Authentication and permission errors propagate so
        consumers can request reauthentication or report them, as do other HTTP errors.

        With ``reconnect=False`` the iterator raises on the first interruption, and ends
        normally when the connection must be replaced because its token is expiring.
        Cancellation, generator closure and client.close() clean up the socket.
        """
        self._check_open()
        if self._listening:
            raise RuntimeError("Only one event stream may be active per client")
        self._listening = True
        loop = asyncio.get_running_loop()
        delay = INITIAL_BACKOFF
        try:
            while not self._closed.is_set():
                connected_at: float | None = None
                try:
                    async with aclosing(self._authenticated_messages()) as messages:
                        async for event in messages:
                            if isinstance(event, Connected):
                                connected_at = loop.time()
                            yield event
                    if self._closed.is_set() or not reconnect:
                        return
                    # A clean end of _messages means proactive token rotation.
                    await self._auth.refresh()
                except ClientClosedError:
                    if self._closed.is_set():
                        return
                    raise
                except (CloudConnectionError, ProtocolError, ApiError) as error:
                    if self._closed.is_set():
                        return
                    if not reconnect or not _retryable(error):
                        raise
                    if connected_at is not None and loop.time() - connected_at >= STABLE_SECONDS:
                        delay = INITIAL_BACKOFF
                    wait = delay * random.uniform(0.8, 1.2)
                    if isinstance(error, RateLimitError) and error.retry_after is not None:
                        wait = max(wait, error.retry_after)
                    reason = f"{type(error).__name__}: {error}"
                    _LOGGER.debug("Cloud stream interrupted, retrying in %.1fs: %s", wait, reason)
                    yield Disconnected(datetime.now(UTC), reason, wait)
                    await self._wait(wait)
                    delay = min(delay * 2, MAX_BACKOFF)
        finally:
            self._listening = False


def _serial_number(device: DeviceIdentity | str) -> str:
    return canonical_serial(device if isinstance(device, str) else device.serial_number)


def _retryable(error: CombustionCloudError) -> bool:
    if isinstance(error, ApiError) and not isinstance(error, RateLimitError):
        return error.status >= 500 or error.status in RETRYABLE_STATUSES
    return True
