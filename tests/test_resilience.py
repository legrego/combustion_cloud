"""Long-running behavior: bad messages, outages, revoked sessions and shutdown races."""

import asyncio
import functools
import gc
import logging
import time
from contextlib import aclosing
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import aiohttp
import pytest
from conftest import ACCESS, REFRESH, SERIAL, UID

import combustion_cloud.client as client_module
from combustion_cloud import (
    ApiError,
    AuthenticationError,
    ClientClosedError,
    CloudConnectionError,
    CloudEvent,
    CombustionCloudClient,
    Connected,
    DeviceIdentity,
    Disconnected,
    PermissionDeniedError,
    ProtocolError,
    RateLimitError,
)
from combustion_cloud.transport import google_error_code


async def login(client):
    return await client.login("someone@example.test", "test-secret")


def expire(client):
    client._auth.tokens = replace(client._auth.tokens, expires_at=datetime.now(UTC))


# --- Unreadable messages


@pytest.mark.parametrize(
    "frame,delivered",
    [
        ({"message": "Internal server error", "connectionId": "a", "requestId": "b"}, False),
        ([1, 2], False),
        ({"type": "pong"}, True),
        ({"type": "future_update", "timestamp": 1763900000, "data": {}}, True),
        ({"type": "user_preferences_update", "data": None}, True),
        ({"type": "probe_status_update", "data": {}}, True),
    ],
)
async def test_unexpected_messages_do_not_end_the_stream(service, frame, delivered):
    service.ws_behaviors = [[frame, frame]]
    async with CombustionCloudClient() as client:
        await login(client)
        async with aclosing(client.events()) as events:
            assert isinstance(await anext(events), Connected)
            if delivered:
                for _ in range(2):
                    event = await anext(events)
                    assert event.status is None
                    assert event.raw["type"] == frame["type"]
            assert (await anext(events)).status is not None


async def test_unreadable_messages_warn_once_without_payloads(service, caplog):
    caplog.set_level(logging.DEBUG, "combustion_cloud")
    service.ws_behaviors = [[{"message": "private", "connectionId": "private"}] * 3]
    async with CombustionCloudClient() as client:
        await login(client)
        async with aclosing(client.events()) as events:
            await anext(events)
            await anext(events)
    levels = [r.levelname for r in caplog.records if "Unreadable" in r.message]
    assert levels == ["WARNING", "DEBUG", "DEBUG"]
    assert "private" not in caplog.text


async def test_server_messages_cannot_imitate_lifecycle_events(service):
    service.ws_behaviors = [[{"type": "disconnected", "data": {}}]]
    async with CombustionCloudClient() as client:
        await login(client)
        async with aclosing(client.events()) as events:
            await anext(events)
            assert isinstance(await anext(events), CloudEvent)


# --- Reconnecting


async def collect_waits(client, monkeypatch, count):
    wait = AsyncMock()
    monkeypatch.setattr(client, "_wait", wait)
    monkeypatch.setattr(client_module.random, "uniform", lambda _low, _high: 1.0)
    async with aclosing(client.events()) as events:
        disconnects = 0
        async for event in events:
            disconnects += isinstance(event, Disconnected)
            if disconnects == count:
                break
        await anext(events)  # Run the last wait.
    return [call.args[0] for call in wait.await_args_list]


async def test_short_lived_connections_back_off(service, monkeypatch):
    service.ws_behaviors = ["close"] * 9
    async with CombustionCloudClient() as client:
        await login(client)
        waits = await collect_waits(client, monkeypatch, 8)
    assert waits == [1, 2, 4, 8, 16, 32, 60, 60]


async def test_stable_idle_connections_reset_backoff(service, monkeypatch):
    monkeypatch.setattr(client_module, "STABLE_SECONDS", 0)
    service.ws_behaviors = ["close"] * 5
    async with CombustionCloudClient() as client:
        await login(client)
        assert await collect_waits(client, monkeypatch, 4) == [1, 1, 1, 1]


@pytest.mark.parametrize("code", [408, 425, 429, 500, 503])
async def test_transient_handshake_errors_reconnect(service, monkeypatch, code):
    service.ws_statuses = [code, 200]
    async with CombustionCloudClient() as client:
        await login(client)
        monkeypatch.setattr(client, "_wait", AsyncMock())
        async with aclosing(client.events()) as events:
            assert isinstance(await anext(events), Disconnected)
            assert isinstance(await anext(events), Connected)


@pytest.mark.parametrize("code", [400, 404, 410])
async def test_permanent_handshake_errors_propagate(service, code):
    service.ws_statuses = [code]
    async with CombustionCloudClient() as client:
        await login(client)
        async with aclosing(client.events()) as events:
            with pytest.raises(ApiError) as caught:
                await anext(events)
            assert caught.value.status == code


async def test_403_handshake_refreshes_once(service):
    service.ws_statuses = [403, 200]
    async with CombustionCloudClient() as client:
        await login(client)
        async with aclosing(client.events()) as events:
            assert isinstance(await anext(events), Connected)
        assert service.refreshes == 1


async def test_malformed_refresh_response_is_retried(service, monkeypatch):
    original = service.credentials
    broken = [True]
    monkeypatch.setattr(
        service,
        "credentials",
        lambda refresh: {} if refresh and broken and broken.pop() else original(refresh),
    )
    async with CombustionCloudClient() as client:
        await login(client)
        expire(client)
        monkeypatch.setattr(client, "_wait", AsyncMock())
        async with aclosing(client.events()) as events:
            event = await anext(events)
            assert isinstance(event, Disconnected)
            assert event.reason.startswith("ProtocolError")
            assert isinstance(await anext(events), Connected)


async def test_handshake_obeys_the_client_timeout(service):
    service.ws_gate = asyncio.Event()
    async with aiohttp.ClientSession() as session:
        client = CombustionCloudClient(session, timeout=0.2)
        await login(client)
        async with aclosing(client.events(reconnect=False)) as events:
            with pytest.raises(CloudConnectionError, match="TimeoutError"):
                await asyncio.wait_for(anext(events), timeout=2)
        service.ws_gate.set()
        await client.close()


async def test_slow_consumer_keeps_its_connection(service, monkeypatch):
    original = aiohttp.ClientSession.ws_connect
    monkeypatch.setattr(
        aiohttp.ClientSession,
        "ws_connect",
        lambda self, url, **kwargs: original(self, url, **{**kwargs, "heartbeat": 0.1}),
    )
    async with CombustionCloudClient() as client:
        await login(client)
        async with aclosing(client.events()) as events:
            assert isinstance(await anext(events), Connected)
            await asyncio.sleep(0.5)  # Well past the heartbeat and its response deadline.
            assert (await anext(events)).status is not None
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(anext(events), timeout=0.2)


# --- Account sessions


def google_error(message, **details):
    return {"error": {"code": 400, "message": message, **details}}


@pytest.mark.parametrize(
    "body,exception,code",
    [
        (google_error("INVALID_LOGIN_CREDENTIALS"), AuthenticationError, None),
        (google_error("USER_DISABLED : contact someone"), AuthenticationError, None),
        (
            google_error("TOO_MANY_ATTEMPTS_TRY_LATER : Access disabled"),
            RateLimitError,
            "TOO_MANY_ATTEMPTS_TRY_LATER",
        ),
        (
            google_error(
                "API key not valid. Please pass a valid API key.",
                details=[{"reason": "API_KEY_INVALID"}],
            ),
            ApiError,
            "API_KEY_INVALID",
        ),
        (google_error("FUTURE_FAILURE"), ApiError, "FUTURE_FAILURE"),
        ({"unexpected": ACCESS}, ApiError, None),
    ],
)
async def test_only_rejected_credentials_ask_for_sign_in(service, body, exception, code):
    service.auth_status, service.auth_error = 400, body
    async with CombustionCloudClient() as client:
        with pytest.raises(exception) as caught:
            await login(client)
        assert type(caught.value) is exception
        assert getattr(caught.value, "code", None) == code
        assert ACCESS not in str(caught.value)


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"[]",
        b"null",
        b'{"error": "text"}',
        b'{"error": {"message": "someone@example.test"}}',
        b'{"error": {"message": 1, "details": [1]}}',
        b'{"error": {"details": 1}}',
    ],
)
def test_error_codes_never_contain_other_text(body):
    assert google_error_code(body) is None


async def test_revoked_session_is_refused_once_and_remembered(service):
    service.reject_access = True
    service.refresh_statuses = [400] * 10
    service.auth_error = google_error("TOKEN_EXPIRED")
    async with CombustionCloudClient() as client:
        await login_with(service, client)
        results = await asyncio.gather(
            *(client.get_status(SERIAL) for _ in range(8)), return_exceptions=True
        )
        assert {type(result) for result in results} == {AuthenticationError}
        with pytest.raises(AuthenticationError):
            await client.get_status(SERIAL)
        assert service.refreshes == 1
        service.refreshes = 0
        service.reject_access = False
        await login_with(service, client)  # Signing in again recovers.
        assert await client.get_status(SERIAL)


async def login_with(service, client):
    error, service.auth_error = service.auth_error, None
    await login(client)
    service.auth_error = error


async def test_outage_costs_one_refresh_per_batch_of_callers(service):
    service.refresh_statuses = [503, 200]
    async with CombustionCloudClient() as client:
        await login(client)
        expire(client)
        results = await asyncio.gather(
            *(client.get_status(SERIAL) for _ in range(8)), return_exceptions=True
        )
        assert {type(result) for result in results} == {ApiError}
        assert service.refreshes == 1
        assert await client.get_status(SERIAL)  # Not remembered: the next call tries again.


async def test_cancelled_refresh_is_taken_over(service):
    async with CombustionCloudClient() as client:
        await login(client)
        expire(client)
        first = asyncio.create_task(client.get_status(SERIAL))
        second = asyncio.create_task(client.get_status(SERIAL))
        await asyncio.sleep(0.003)
        first.cancel()
        assert await second
        with pytest.raises(asyncio.CancelledError):
            await first


async def test_broken_token_callback_does_not_fail_sign_in(service, caplog):
    def callback(tokens):
        try:
            raise ValueError(tokens.id_token)
        except ValueError as error:
            raise KeyError(tokens.refresh_token, tokens.uid) from error

    async with CombustionCloudClient(on_token_update=callback) as client:
        tokens = await login(client)
        assert client.tokens is tokens
    assert "Error in token update callback: KeyError" in caplog.text
    assert "in callback" in caplog.text  # The traceback shows where it failed.
    for private in (ACCESS, REFRESH, UID):
        assert private not in caplog.text


async def save_async(_tokens):
    raise AssertionError("Must not run")


@pytest.mark.parametrize("callback", [save_async, functools.partial(save_async)])
def test_async_token_callback_is_refused(callback):
    with pytest.raises(TypeError, match="synchronous"):
        CombustionCloudClient(on_token_update=callback)


@pytest.mark.filterwarnings("error")
async def test_coroutine_from_token_callback_is_reported(service, caplog):
    async with CombustionCloudClient(on_token_update=lambda tokens: save_async(tokens)) as client:
        tokens = await login(client)
        assert client.tokens is tokens
        gc.collect()  # An unawaited coroutine would warn here.
    assert "Token update callback returned a coroutine, which was not run" in caplog.text


async def test_token_callback_may_start_a_task(service, caplog):
    saved = []

    async def save(tokens):
        saved.append(tokens)

    tasks = []

    def callback(tokens):
        tasks.append(asyncio.create_task(save(tokens)))
        return tasks[-1]

    async with CombustionCloudClient(on_token_update=callback) as client:
        tokens = await login(client)
        await asyncio.gather(*tasks)
    assert saved == [tokens]
    assert not caplog.records


async def test_errors_name_their_cause_without_urls(service, caplog):
    caplog.set_level(logging.DEBUG, "combustion_cloud")
    async with CombustionCloudClient() as client:
        await login(client)
        service.api_status = 503
        with pytest.raises(ApiError):
            await client.get_status(SERIAL)
    assert "GET request failed: ApiError: Cloud service returned HTTP 503" in caplog.text
    for private in (SERIAL, UID, ACCESS, "127.0.0.1"):
        assert private not in caplog.text


# --- Closing


async def test_refresh_finishing_after_close_does_not_restore_the_session(service):
    updates = []
    async with aiohttp.ClientSession() as session:
        client = CombustionCloudClient(session, on_token_update=updates.append)
        await login(client)
        task = asyncio.create_task(client.refresh())
        await asyncio.sleep(0.003)
        await client.close()
        with pytest.raises(ClientClosedError):
            await task
        assert client.tokens is None
        assert len(updates) == 1


@pytest.mark.parametrize("status", [200, 400, 503])
async def test_operations_in_flight_at_close_never_ask_for_sign_in(service, status):
    service.refresh_statuses = [status]
    async with aiohttp.ClientSession() as session:
        client = CombustionCloudClient(session)
        await login(client)
        expire(client)
        tasks = [asyncio.create_task(client.get_status(SERIAL)) for _ in range(3)]
        await asyncio.sleep(0.003)
        await client.close()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        assert {type(result) for result in results} == {ClientClosedError}


async def test_rejected_request_in_flight_at_close(service, monkeypatch):
    async with aiohttp.ClientSession() as session:
        client = CombustionCloudClient(session)
        await login(client)
        original = client._transport._json

        async def slow(*args):
            service.reject_all = True
            await asyncio.sleep(0.02)
            return await original(*args)

        monkeypatch.setattr(client._transport, "_json", slow)
        task = asyncio.create_task(client.get_status(SERIAL))
        await asyncio.sleep(0.005)
        await client.close()
        with pytest.raises(ClientClosedError):
            await task


async def test_stream_refreshing_at_close_ends_normally(service):
    async with aiohttp.ClientSession() as session:
        client = CombustionCloudClient(session)
        await login(client)
        expire(client)
        async with aclosing(client.events()) as events:
            task = asyncio.create_task(anext(events, None))
            await asyncio.sleep(0.003)
            await client.close()
            assert await asyncio.wait_for(task, timeout=2) is None


async def test_close_interrupts_a_handshake(service):
    service.ws_gate = asyncio.Event()
    async with aiohttp.ClientSession() as session:
        client = CombustionCloudClient(session)
        await login(client)
        async with aclosing(client.events()) as events:
            task = asyncio.create_task(anext(events, None))
            await asyncio.sleep(0.05)
            started = time.monotonic()
            await asyncio.gather(client.close(), client.close())
            await client.close()
            assert await asyncio.wait_for(task, timeout=2) is None
            assert time.monotonic() - started < 1
        assert client._handshake is None
        assert not client._listening
        service.ws_gate.set()


async def test_closing_again_while_a_handshake_unwinds(service, monkeypatch):
    async def slow_to_cancel(*_args, **_kwargs):
        try:
            await asyncio.sleep(10)
        finally:
            await asyncio.sleep(0.05)

    monkeypatch.setattr(aiohttp.ClientSession, "ws_connect", slow_to_cancel)
    client = CombustionCloudClient()
    await login(client)
    async with aclosing(client.events()) as events:
        task = asyncio.create_task(anext(events, None))
        await asyncio.sleep(0.01)
        await client.close()
        await asyncio.sleep(0.01)
        await client.close()
        assert await asyncio.wait_for(task, timeout=2) is None


async def test_externally_closed_session_still_raises(service):
    session = aiohttp.ClientSession()
    client = CombustionCloudClient(session)
    await login(client)
    await session.close()
    async with aclosing(client.events()) as events:
        with pytest.raises(ClientClosedError):
            await anext(events)
    await client.close()


# --- Snapshots and identity


async def test_snapshot_reports_devices_that_cannot_be_read(service):
    service.associations = [
        {"serial_number": SERIAL, "type": "PROBE"},
        {"serial_number": "C0FFEE02", "type": "PROBE"},
        {"serial_number": "GAUGE1", "type": "GAUGE"},
        {"serial_number": "C0FFEE03", "type": "PROBE"},
        {"unreadable": True},
    ]
    service.device_statuses = {
        "C0FFEE02": 404,
        "GAUGE1": {"device_serial_number": "GAUGE1", "temperature": 110.5},
        "C0FFEE03": {"device_serial_number": "C0FFEE03", "device_type": "GAUGE"},
    }
    async with CombustionCloudClient() as client:
        await login(client)
        snapshot = await client.get_snapshot()
    gauge = DeviceIdentity("GAUGE1", "GAUGE")
    assert set(snapshot.statuses) == {DeviceIdentity(SERIAL, "PROBE"), gauge}
    assert snapshot.statuses[gauge].identity == gauge
    assert snapshot.statuses[gauge].temperature == 110.5
    assert snapshot.errors[DeviceIdentity("C0FFEE02", "PROBE")].status == 404
    assert isinstance(snapshot.errors[DeviceIdentity("C0FFEE03", "PROBE")], ProtocolError)
    assert snapshot.account.skipped_associations == 1
    with pytest.raises(TypeError):
        snapshot.statuses[gauge] = None
    plain = snapshot.as_dict()
    assert len(plain["statuses"]) == 2
    assert {item["error"] for item in plain["errors"]} == {"ApiError", "ProtocolError"}


async def test_snapshot_raises_when_the_account_cannot_be_read(service):
    async with CombustionCloudClient() as client:
        await login(client)
        service.api_status = 503
        with pytest.raises(ApiError):
            await client.get_snapshot()


async def test_snapshot_raises_authentication_errors(service, monkeypatch):
    async with CombustionCloudClient() as client:
        await login(client)
        monkeypatch.setattr(client, "get_status", AsyncMock(side_effect=AuthenticationError("x")))
        with pytest.raises(AuthenticationError):
            await client.get_snapshot()
        error = PermissionDeniedError(403)
        monkeypatch.setattr(client, "get_status", AsyncMock(side_effect=error))
        snapshot = await client.get_snapshot()
        assert list(snapshot.errors.values()) == [error]


@pytest.mark.parametrize("device", [SERIAL, SERIAL.lower(), DeviceIdentity.probe(int(SERIAL, 16))])
async def test_probes_can_be_requested_by_any_spelling(service, device):
    async with CombustionCloudClient() as client:
        await login(client)
        status = await client.get_status(device)
        assert status.identity == DeviceIdentity(SERIAL, "PROBE")
        assert service.calls[-1][1].split("/")[-2] == SERIAL
        assert await client.get_preferences(device)


async def test_status_for_another_device_is_rejected(service):
    service.status["device_serial_number"] = "C0FFEE99"
    async with CombustionCloudClient() as client:
        await login(client)
        with pytest.raises(ProtocolError):
            await client.get_status(SERIAL)
