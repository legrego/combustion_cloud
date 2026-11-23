"""Exercise real aiohttp requests against a local fake service."""

import asyncio
from contextlib import aclosing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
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
    Disconnected,
    PermissionDeniedError,
    RateLimitError,
)


async def login(client):
    return await client.login("someone@example.test", "test-secret")


async def test_login_snapshots_preferences_and_history(service):
    updates = []
    async with CombustionCloudClient(on_token_update=updates.append) as client:
        tokens = await login(client)
        assert "synthetic" not in repr(tokens)
        account = await client.get_account()
        assert len(account.devices) == 1
        assert account.devices[0].serial_number == SERIAL
        assert account.devices[0].product_type == "PROBE"
        assert (await client.get_status(SERIAL)).virtual_temperature("core") == 21
        preferences = await client.get_preferences(SERIAL)
        with pytest.raises(TypeError):
            preferences["preferences"]["name"] = "Changed"
        history = await client.get_sessions(page=2, page_size=2)
        assert history.page == 2
        assert history.total_pages == 3
        assert history.sessions[0]["device_type"] == 1
        assert updates == [tokens]
    assert all(method == "GET" for method, path, _, _ in service.calls if path.startswith("/api"))


async def test_resume_uses_only_refresh_token_and_rotates_persisted_state(service):
    updates = []
    async with CombustionCloudClient(on_token_update=updates.append) as client:
        tokens = await client.resume(f"{REFRESH}-0")
        assert tokens.uid == UID
        assert tokens.refresh_token == f"{REFRESH}-1"
        await client.get_account()
        assert len(updates) == 1
    assert not any(path.startswith("/identity/") for _, path, _, _ in service.calls)


async def test_concurrent_401s_share_one_refresh(service):
    service.reject_access = True
    async with CombustionCloudClient() as client:
        await login(client)
        results = await asyncio.gather(*(client.get_status(SERIAL) for _ in range(8)))
        assert len(results) == 8
        assert service.refreshes == 1


async def test_expiring_token_is_renewed_proactively(service):
    async with CombustionCloudClient() as client:
        tokens = await login(client)
        client._auth.tokens = replace(tokens, expires_at=datetime.now(UTC) + timedelta(seconds=30))
        await asyncio.gather(client.get_account(), client.get_status(SERIAL))
        assert service.refreshes == 1


async def test_rejected_credentials_do_not_leak_responses_or_loop(service):
    service.auth_status = 400
    service.auth_error = {
        "error": {"message": "INVALID_LOGIN_CREDENTIALS", "echo": ACCESS},
    }
    async with CombustionCloudClient() as client:
        with pytest.raises(AuthenticationError) as caught:
            await login(client)
        assert ACCESS not in str(caught.value)
        assert client.tokens is None
    assert len(service.calls) == 1


async def test_persistent_401_retries_only_once(service):
    service.reject_all = True
    async with CombustionCloudClient() as client:
        await login(client)
        with pytest.raises(AuthenticationError):
            await client.get_status(SERIAL)
        assert service.refreshes == 1
        assert sum(path.endswith("/status") for _, path, _, _ in service.calls) == 2


@pytest.mark.parametrize(
    "code,exception", [(403, PermissionDeniedError), (429, RateLimitError), (503, ApiError)]
)
async def test_http_error_classification_and_safe_text(service, code, exception):
    service.api_status = code
    async with CombustionCloudClient() as client:
        await login(client)
        with pytest.raises(exception) as caught:
            await client.get_account()
        assert caught.value.status == code
        assert ACCESS not in str(caught.value)
        if code == 429:
            assert caught.value.retry_after == 12
        assert service.refreshes == 0


async def test_shared_session_is_not_changed_or_closed(service):
    async with aiohttp.ClientSession(headers={"X-Consumer": "test"}) as session:
        original = dict(session.headers)
        client = CombustionCloudClient(session)
        await login(client)
        await client.get_account()
        await client.close()
        await client.close()
        assert not session.closed
        assert dict(session.headers) == original
        with pytest.raises(ClientClosedError):
            await client.get_account()
        with pytest.raises(ClientClosedError):
            await login(client)


async def test_owned_session_is_closed(service):
    client = CombustionCloudClient()
    await login(client)
    session = client._transport.session
    await client.close()
    assert session.closed
    assert client.tokens is None


async def test_operations_require_sign_in_and_validate_arguments():
    async with CombustionCloudClient() as client:
        with pytest.raises(AuthenticationError):
            await client.get_account()
        with pytest.raises(AuthenticationError):
            await client.refresh()
        with pytest.raises(ValueError):
            await client.resume("")
        with pytest.raises(ValueError):
            await client.login("", "")
        with pytest.raises(ValueError):
            await client.get_status("")
        with pytest.raises(ValueError):
            await client.get_sessions(page=0)


async def test_live_stream_and_snapshot_headers_and_explicit_generator_close(service):
    async with CombustionCloudClient() as client:
        await login(client)
        async with aclosing(client.events()) as events:
            assert isinstance(await anext(events), Connected)
            event = await anext(events)
            assert event.status.identity.serial_number == SERIAL
            await client.get_status(SERIAL)
            assert service.calls[-1][3]["CI-WebSocket-Id"] == "synthetic-connection"
            second = client.events()
            with pytest.raises(RuntimeError):
                await anext(second)
        assert client._socket is None
        assert client._connection_id is None
        assert not client._listening


async def test_stream_reconnects_after_unexpected_close(service, monkeypatch):
    service.ws_behaviors = ["close", "status"]
    async with CombustionCloudClient() as client:
        await login(client)
        wait = AsyncMock()
        monkeypatch.setattr(client, "_wait", wait)
        async with aclosing(client.events()) as events:
            kinds = [type(await anext(events)) for _ in range(4)]
            assert kinds == [Connected, Disconnected, Connected, CloudEvent]
        wait.assert_awaited_once()
        assert service.refreshes == 0


async def test_retry_after_is_respected_in_stream(service, monkeypatch):
    service.ws_statuses = [429, 200]
    async with CombustionCloudClient() as client:
        await login(client)
        wait = AsyncMock()
        monkeypatch.setattr(client, "_wait", wait)
        async with aclosing(client.events()) as events:
            event = await anext(events)
            assert isinstance(event, Disconnected)
            assert event.retry_after >= 2
            assert isinstance(await anext(events), Connected)
        assert wait.await_args.args[0] >= 2


async def test_401_websocket_handshake_refreshes_once(service):
    service.ws_statuses = [401, 200]
    async with CombustionCloudClient() as client:
        await login(client)
        async with aclosing(client.events()) as events:
            assert isinstance(await anext(events), Connected)
            assert (await anext(events)).status is not None
        assert service.refreshes == 1


async def test_persistent_ws_401_and_permission_errors_propagate(service):
    async with CombustionCloudClient() as client:
        await login(client)
        service.ws_statuses = [401, 401]
        async with aclosing(client.events()) as events:
            with pytest.raises(AuthenticationError) as caught:
                await anext(events)
            assert ACCESS not in str(caught.value)
        assert service.refreshes == 1
        service.ws_statuses = [403, 403]
        async with aclosing(client.events()) as events:
            with pytest.raises(PermissionDeniedError):
                await anext(events)
        assert service.refreshes == 2


@pytest.mark.parametrize("behavior", ["invalid", "binary"])
async def test_malformed_messages_are_skipped(service, behavior, caplog):
    service.ws_behaviors = [behavior]
    async with CombustionCloudClient() as client:
        await login(client)
        async with aclosing(client.events()) as events:
            await anext(events)
            assert (await anext(events)).status is not None
        assert client._socket is None
    assert [r.levelname for r in caplog.records if "Unreadable" in r.message] == ["WARNING"]


async def test_unknown_stream_events_are_preserved(service):
    service.ws_behaviors = ["unknown"]
    async with CombustionCloudClient() as client:
        await login(client)
        async with aclosing(client.events()) as events:
            await anext(events)
            event = await anext(events)
            assert event.type == "future_update"
            assert event.data["future"] == 1


async def test_close_wakes_backoff(service):
    service.ws_behaviors = ["close"]
    client = CombustionCloudClient()
    await login(client)
    async with aclosing(client.events()) as events:
        await anext(events)
        assert isinstance(await anext(events), Disconnected)
        task = asyncio.create_task(anext(events, None))
        await asyncio.sleep(0)
        await client.close()
        assert await asyncio.wait_for(task, timeout=1) is None


async def test_cancelled_consumer_cleans_up_socket(service):
    async with CombustionCloudClient() as client:
        await login(client)
        ready = asyncio.Event()

        async def consume():
            async with aclosing(client.events()) as events:
                async for event in events:
                    if isinstance(event, CloudEvent) and event.status is not None:
                        ready.set()

        task = asyncio.create_task(consume())
        await asyncio.wait_for(ready.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert client._socket is None
        assert not client._listening


async def test_reconnect_false_propagates_disconnect(service):
    service.ws_behaviors = ["close"]
    async with CombustionCloudClient() as client:
        await login(client)
        async with aclosing(client.events(reconnect=False)) as events:
            await anext(events)
            with pytest.raises(CloudConnectionError):
                await anext(events)


async def test_token_rotation_reconnects_before_expiry(service, monkeypatch):
    async with CombustionCloudClient() as client:
        await login(client)
        async with aclosing(client.events()) as events:
            await anext(events)

            class Clock:
                advanced = True

                @classmethod
                def now(cls, tz):
                    result = datetime.now(tz)
                    if cls.advanced:
                        cls.advanced = False
                        return result + timedelta(hours=2)
                    return result

            monkeypatch.setattr(client_module, "datetime", Clock)
            assert isinstance(await anext(events), Connected)
            assert service.refreshes == 1
            assert (await anext(events)).status is not None


async def test_refresh_network_failure_is_retried_by_stream(service, monkeypatch):
    async with CombustionCloudClient() as client:
        tokens = await login(client)
        client._auth.tokens = replace(tokens, expires_at=datetime.now(UTC))
        service.refresh_statuses = [503, 200]
        monkeypatch.setattr(client, "_wait", AsyncMock())
        async with aclosing(client.events()) as events:
            assert isinstance(await anext(events), Disconnected)
            assert isinstance(await anext(events), Connected)
        assert service.refreshes == 2
