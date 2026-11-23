"""Protect error boundaries, response limits and malformed authentication data."""

import asyncio
from contextlib import aclosing
from unittest.mock import patch

import aiohttp
import pytest

import combustion_cloud.transport as transport_module
from combustion_cloud import (
    AuthenticationError,
    ClientClosedError,
    CloudConnectionError,
    CombustionCloudClient,
    ProtocolError,
)


@pytest.mark.parametrize("expiry", [None, "nan", "infinity", -1, True, [], 30])
async def test_malformed_auth_lifetime(service, monkeypatch, expiry):
    original = service.credentials

    def credentials(refresh):
        data = original(refresh)
        data["expiresIn"] = expiry
        return data

    monkeypatch.setattr(service, "credentials", credentials)
    async with CombustionCloudClient() as client:
        with pytest.raises(ProtocolError):
            await client.login("someone@example.test", "test-secret")
        assert client.tokens is None


async def test_missing_auth_fields(service, monkeypatch):
    monkeypatch.setattr(service, "credentials", lambda _: {})
    async with CombustionCloudClient() as client:
        with pytest.raises(ProtocolError):
            await client.login("someone@example.test", "test-secret")


@pytest.mark.parametrize("body", [b"not-json-with-synthetic-secret", b"[]", b'"synthetic-secret"'])
async def test_malformed_rest_response_does_not_leak(service, body):
    async with CombustionCloudClient() as client:
        await client.login("someone@example.test", "test-secret")
        service.response_override = body
        with pytest.raises(ProtocolError) as caught:
            await client.get_account()
        assert "synthetic-secret" not in str(caught.value)


async def test_response_buffer_is_bounded(service, monkeypatch):
    async with CombustionCloudClient() as client:
        await client.login("someone@example.test", "test-secret")
        monkeypatch.setattr(transport_module, "MAX_RESPONSE_BYTES", 10)
        with pytest.raises(ProtocolError, match="size limit"):
            await client.get_account()


async def test_low_level_http_errors_are_not_exposed(service):
    async with CombustionCloudClient() as client:
        await client.login("someone@example.test", "test-secret")
        with patch.object(
            aiohttp.ClientSession,
            "request",
            side_effect=aiohttp.ClientError("token=private-secret"),
        ):
            with pytest.raises(CloudConnectionError) as caught:
                await client.get_account()
        assert "private-secret" not in str(caught.value)
        assert caught.value.__suppress_context__


async def test_closed_injected_session_cannot_be_used():
    session = aiohttp.ClientSession()
    await session.close()
    async with CombustionCloudClient(session) as client:
        with pytest.raises(ClientClosedError):
            await client.login("someone@example.test", "test-secret")


async def test_close_unblocks_an_active_stream(service):
    client = CombustionCloudClient()
    await client.login("someone@example.test", "test-secret")
    async with aclosing(client.events()) as events:
        await anext(events)
        await anext(events)
        waiting = asyncio.create_task(anext(events, None))
        await asyncio.sleep(0)
        await client.close()
        assert await asyncio.wait_for(waiting, timeout=1) is None
    assert not client._listening


async def test_refreshed_uid_must_match_signed_in_account(service, monkeypatch):
    async with CombustionCloudClient() as client:
        await client.login("someone@example.test", "test-secret")
        original = service.credentials

        def credentials(refresh):
            result = original(refresh)
            result["user_id"] = "another-account"
            return result

        monkeypatch.setattr(service, "credentials", credentials)
        with pytest.raises(AuthenticationError):
            await client.refresh()


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan")])
def test_invalid_timeout(timeout):
    with pytest.raises(ValueError):
        CombustionCloudClient(timeout=timeout)
