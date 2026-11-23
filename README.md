# combustion_cloud

An asynchronous, read-only Python client for **Combustion MeatNet Cloud**. It uses
HTTP snapshots and WebSocket updates to read account-linked devices from outside
Bluetooth range. It is independent of Home Assistant and of
[`combustion_ble`](https://github.com/legrego/combustion_ble).

Home Assistant is the primary integration target: you can inject its shared
`aiohttp.ClientSession`, persist a refresh token rather than a password, cancel the
live stream on unload, and distinguish authentication failures from network errors.
The package has no Home Assistant dependency.

## Status

This is an initial, experimental client for an **undocumented service**. Protocol
research used Android app v3.3.17 and a successful read-only capture on November 23,
2026. Email/password sign-in, token exchange, three probe snapshots/preferences,
cook metadata, live probe messages and an intentional reconnect were verified.

Gauge and Engine payloads are represented but have not been verified live. Natural
token expiration, recovery from network failures, and long-running operation have
automated tests but still need real-device soak testing. Historical sample downloads,
Google sign-in UI, account linking and device control are outside this first release.

You need a **Combustion account**, linked devices, and a WiFi accessory or another
device running the Combustion app to upload readings. A store account is separate.
Target temperatures, SafeCook configuration and other physical commands continue
to require Bluetooth. See [Combustion's MeatNet Cloud overview](https://combustion.inc/pages/features/meat-net-cloud-watch-your-cook-from-anywhere).

## Install from this checkout

Requires Python 3.11 or newer:

```sh
python -m pip install .
```

The runtime dependency is `aiohttp>=3.12,<4`. There is no published PyPI release yet.

## Read linked devices

```python
import asyncio
import getpass

from combustion_cloud import CombustionCloudClient


async def main():
    email = input("Combustion email: ")
    password = getpass.getpass("Password: ")
    async with CombustionCloudClient() as client:
        await client.login(email, password)
        account = await client.get_account()
        for device in account.devices:
            status = await client.get_status(device.serial_number)
            print(device.serial_number, status.is_fresh(), status.temperatures)
            print("Core:", status.virtual_temperature("core"))


asyncio.run(main())
```

For a runnable read-only example, use `python examples/watch.py`. It prompts locally
and prints temperatures without logging passwords or tokens. Ctrl-C stops it.

## Listen for live updates

```python
from contextlib import aclosing

from combustion_cloud import DeviceStore

store = DeviceStore()
async with aclosing(client.events()) as events:
    async for event in events:
        if event.type == "connected":
            # No initial WebSocket snapshot is assumed. Reconcile on every connection.
            account = await client.get_account()
            for device in account.devices:
                store.update(await client.get_status(device.serial_number))
        elif event.status is not None:
            if store.update(event.status):
                print(event.status.identity, event.status.virtual_temperature("core"))
        elif event.type == "disconnected":
            print("Reconnecting in", event.data["retry_after"], "seconds")
```

Use one `events()` iterator per client. It starts no hidden tasks. Transient network
and server failures use exponential backoff with jitter; HTTP 429 respects
`Retry-After`. HTTP 401 retries once after refreshing credentials. Authentication,
permission and malformed-protocol errors propagate to the caller. Active sockets
are rotated before the ID token expires. `reconnect=False` disables network retries.

Wrap the iterator in `aclosing` when breaking early. Cancellation or `client.close()`
also closes the active socket. Closing the client wakes a pending reconnect wait.

## Freshness and state

**HTTP 200 does not mean a device is online.** The verified capture returned one
snapshot about four weeks old. `DeviceStatus.sampled_at` comes from
`collected_timestamp`; `published_at` is the later cloud timestamp. Neither is
replaced by local receipt time. Missing sample times are treated as not fresh.

`status.is_fresh()` defaults to 30 seconds and allows five seconds of future clock
skew. Supply a different `timedelta` if appropriate for your uploader. `DeviceStore`
rejects older samples, preventing a late REST response from overwriting a newer live
message. Consumers own availability timers so a silent device can become unavailable
even when no event arrives. A connected socket does not make every linked device online.

Temperatures are Celsius. `sample_period_ms` is milliseconds. Virtual selectors
such as `T1` refer to positions in the eight-temperature tuple. Prediction state,
mode, type, battery state and SafeCook values are strings, with unfamiliar values
preserved. Inactive predictions and the invalid `131071` countdown value produce
`remaining_seconds=None`. The client does not locally calculate food safety or
decrement countdowns. All raw JSON mappings are detached and recursively immutable;
unknown fields remain accessible in `raw` or event `data`.

## Home Assistant integration

See [the integration notes](docs/home-assistant.md). A minimal session setup is:

```python
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from combustion_cloud import CombustionCloudClient

client = CombustionCloudClient(
    session=async_get_clientsession(hass),
    on_token_update=persist_session,
)
await client.resume(saved_refresh_token)
```

`persist_session(tokens)` is a synchronous callback called whenever credentials are
issued or rotated. Persist `tokens.refresh_token` using the consumer's credential
storage. Never log this object or put credentials in diagnostic reports. The token
dataclass hides all fields from `repr`, and exceptions exclude URLs and server bodies.
Do not enable HTTP wire tracing on authenticated requests.

The client never changes default headers or closes an injected session. It closes
a session it created itself. Explicit `close()` is idempotent; a closed client cannot
be reused. A client instance represents one account.

## Public API

- `login(email, password)` / `resume(refresh_token)` / `refresh()` return `AuthTokens`.
- `get_account()` returns current linked `DeviceIdentity` values and preferences.
- `get_status(serial_number)` returns an immutable `DeviceStatus`.
- `get_preferences(serial_number)` returns immutable device metadata/preferences.
- `get_sessions(page=1, page_size=20)` returns one `SessionPage` of cook metadata.
- `events(reconnect=True)` yields `CloudEvent` values and connection lifecycle events.
- `close()` releases resources owned by the client.

Exceptions derive from `CombustionCloudError`: `AuthenticationError`,
`ConnectionError`, `ProtocolError`, `ApiError`, `PermissionDeniedError`,
`RateLimitError` and `ClientClosedError`. `ApiError.status` exposes the HTTP status;
`RateLimitError.retry_after` exposes seconds when supplied by the server.

## Development

```sh
python -m venv .venv
.venv/bin/python -m pip install -e '.[dev]'
.venv/bin/pytest
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/mypy
.venv/bin/python -m build
```

Tests use synthetic account/device data and a local fake service, never user
credentials or live accounts. See [protocol evidence](docs/protocol.md) for the
verified contract and remaining uncertainty. This project is unofficial and is not
affiliated with Combustion Inc. Licensed under Apache-2.0.
