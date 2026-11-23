"""Prompt locally and watch probe readings. No credentials are written to disk."""

import asyncio
import getpass
from contextlib import aclosing

from combustion_cloud import (
    AuthenticationError,
    ClientClosedError,
    CloudEvent,
    CombustionCloudClient,
    CombustionCloudError,
    Connected,
    DeviceStatus,
    DeviceStore,
    Disconnected,
)


def show(status: DeviceStatus) -> None:
    print(status.identity.serial_number, "fresh:", status.is_fresh(), status.temperatures)


async def reconcile(client: CombustionCloudClient, store: DeviceStore) -> None:
    try:
        snapshot = await client.get_snapshot()
    except (AuthenticationError, ClientClosedError):
        raise
    except CombustionCloudError as error:
        print(f"Could not read linked devices ({error}); waiting for live updates.")
        return
    for status in snapshot.statuses.values():
        if store.update(status):
            show(status)
    for identity, error in snapshot.errors.items():
        print(identity.serial_number, "could not be read:", error)


async def main(email: str, password: str) -> None:
    store = DeviceStore()
    async with CombustionCloudClient() as client:
        await client.login(email, password)
        del password
        async with aclosing(client.events()) as events:
            async for event in events:
                match event:
                    case Connected():
                        print("Connected; reading linked devices.")
                        await reconcile(client, store)
                    case Disconnected(reason=reason, retry_after=seconds):
                        print(f"Connection interrupted ({reason}); retrying in {seconds:.0f}s.")
                    case CloudEvent(status=status) if status is not None:
                        if store.update(status):
                            show(status)


if __name__ == "__main__":
    try:
        email = input("Combustion account email: ").strip()
        password = getpass.getpass("Password (hidden): ")
        asyncio.run(main(email, password))
    except KeyboardInterrupt:
        pass
    except CombustionCloudError as error:
        print(f"{type(error).__name__}: {error}")
        raise SystemExit(1) from None
