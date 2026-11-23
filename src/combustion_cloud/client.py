"""Read-only HTTP and WebSocket client for Combustion MeatNet Cloud."""

from __future__ import annotations

import asyncio
import json
import random
from collections.abc import AsyncGenerator, Mapping
from contextlib import aclosing
from datetime import UTC, datetime
from typing import Any, cast
from urllib.parse import quote, urlencode

import aiohttp

from .auth import DEFAULT_API_KEY, Auth, AuthTokens, TokenCallback
from .exceptions import (
    ApiError,
    AuthenticationError,
    ClientClosedError,
    ConnectionError,
    PermissionDeniedError,
    ProtocolError,
    RateLimitError,
)
from .models import Account, CloudEvent, DeviceStatus, SessionPage, freeze
from .transport import MAX_RESPONSE_BYTES, Transport, http_error

API_URL = "https://data-api.combustion.inc"
WS_URL = "wss://data-ws.combustion.inc/"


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
        """Stop reconnect waits and the current socket; close only owned resources."""
        self._closed.set()
        try:
            if self._socket is not None:
                await self._socket.close()
        finally:
            self._connection_id = None
            self._auth.tokens = None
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

    async def _device_path(self, serial_number: str) -> str:
        self._check_open()
        if not serial_number:
            raise ValueError("serial_number must not be empty")
        tokens = await self._auth.token()
        return f"/v1/users/{quote(tokens.uid, safe='')}/devices/{quote(serial_number, safe='')}"

    async def get_status(self, serial_number: str) -> DeviceStatus:
        """Read the latest stored status; callers must separately check sample freshness."""
        path = await self._device_path(serial_number)
        data = await self._get(path + "/status")
        status = DeviceStatus.from_data(data)
        if status.identity.serial_number != serial_number:
            raise ProtocolError("Status response has an unexpected device identity")
        return status

    async def get_preferences(self, serial_number: str) -> Mapping[str, Any]:
        """Read immutable device metadata and preferences without changing them."""
        path = await self._device_path(serial_number)
        return cast(Mapping[str, Any], freeze(await self._get(path + "/preferences")))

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

    async def _messages(self, tokens: AuthTokens) -> AsyncGenerator[CloudEvent, None]:
        """Consume one connection, rotating it before its authentication expires."""
        url = WS_URL + "?" + urlencode({"token": tokens.id_token})
        try:
            async with self._transport.session.ws_connect(
                url,
                heartbeat=20,
                max_msg_size=MAX_RESPONSE_BYTES,
                timeout=aiohttp.ClientWSTimeout(ws_close=5),
            ) as socket:
                self._socket = socket
                yield CloudEvent("connected", datetime.now(UTC), freeze({}))
                while not self._closed.is_set():
                    lifetime = (tokens.expires_at - datetime.now(UTC)).total_seconds() - 30
                    if lifetime <= 0:
                        return
                    try:
                        message = await socket.receive(timeout=lifetime)
                    except TimeoutError:
                        return
                    if message.type == aiohttp.WSMsgType.TEXT:
                        try:
                            data = json.loads(message.data)
                        except (ValueError, UnicodeDecodeError):
                            raise ProtocolError("Invalid WebSocket JSON") from None
                        if not isinstance(data, dict):
                            raise ProtocolError("Expected a WebSocket JSON object")
                        connection_id = data.get("connectionId")
                        if isinstance(connection_id, str):
                            self._connection_id = connection_id
                        yield CloudEvent.from_data(data)
                    elif message.type == aiohttp.WSMsgType.ERROR:
                        raise ConnectionError("Cloud WebSocket was interrupted")
                    elif message.type in (
                        aiohttp.WSMsgType.CLOSE,
                        aiohttp.WSMsgType.CLOSED,
                        aiohttp.WSMsgType.CLOSING,
                    ):
                        if self._closed.is_set():
                            return
                        raise ConnectionError("Cloud WebSocket closed")
                    elif message.type == aiohttp.WSMsgType.BINARY:
                        raise ProtocolError("Unexpected binary WebSocket message")
        except aiohttp.WSServerHandshakeError as error:
            raise http_error(
                error.status, error.headers.get("Retry-After") if error.headers else None
            ) from None
        except (aiohttp.ClientError, TimeoutError):
            raise ConnectionError("Cloud WebSocket connection failed") from None
        finally:
            self._socket = None
            self._connection_id = None

    async def _wait(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._closed.wait(), timeout=seconds)
        except TimeoutError:
            pass

    async def _authenticated_messages(self) -> AsyncGenerator[CloudEvent, None]:
        """Retry a rejected socket once with refreshed credentials."""
        tokens = await self._auth.token()
        for attempt in range(2):
            try:
                async with aclosing(self._messages(tokens)) as messages:
                    async for event in messages:
                        yield event
                return
            except AuthenticationError:
                if attempt:
                    raise
                tokens = await self._auth.token(rejected=tokens)

    async def events(self, *, reconnect: bool = True) -> AsyncGenerator[CloudEvent, None]:
        """Yield live messages and connected/disconnected lifecycle events.

        On each connected event, fetch REST snapshots to bootstrap/reconcile state;
        no initial WebSocket snapshot is assumed. Network/5xx failures reconnect
        with bounded exponential backoff and jitter. Auth/permission/protocol
        errors propagate so consumers can request reauthentication or report them.
        Cancellation, generator closure and client.close() clean up the socket.
        """
        self._check_open()
        if self._listening:
            raise RuntimeError("Only one event stream may be active per client")
        self._listening = True
        delay = 1.0
        try:
            while not self._closed.is_set():
                try:
                    async with aclosing(self._authenticated_messages()) as messages:
                        async for event in messages:
                            if event.status is not None:
                                delay = 1.0
                            yield event
                    if self._closed.is_set() or not reconnect:
                        return
                    # A clean end of _messages means proactive token rotation.
                    await self._auth.refresh()
                    continue
                except (ConnectionError, ApiError) as error:
                    if self._closed.is_set():
                        return
                    if isinstance(error, PermissionDeniedError):
                        raise
                    if (
                        isinstance(error, ApiError)
                        and error.status < 500
                        and not isinstance(error, RateLimitError)
                    ):
                        raise
                    if not reconnect:
                        raise
                    wait = delay * random.uniform(0.8, 1.2)
                    if isinstance(error, RateLimitError) and error.retry_after is not None:
                        wait = max(wait, error.retry_after)
                    yield CloudEvent(
                        "disconnected",
                        datetime.now(UTC),
                        freeze(
                            {
                                "reason": type(error).__name__,
                                "retry_after": wait,
                            }
                        ),
                    )
                    await self._wait(wait)
                    delay = min(delay * 2, 60)
        finally:
            self._listening = False
