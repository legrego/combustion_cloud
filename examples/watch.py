"""Prompt locally and watch probe readings. No credentials are written to disk."""

import asyncio
import getpass
from contextlib import aclosing

from combustion_cloud import CombustionCloudClient, CombustionCloudError, DeviceStore


async def main(email: str, password: str) -> None:
    store = DeviceStore()
    async with CombustionCloudClient() as client:
        await client.login(email, password)
        del password
        async with aclosing(client.events()) as events:
            async for event in events:
                if event.type == "connected":
                    print("Connected; reading linked devices.")
                    account = await client.get_account()
                    for device in account.devices:
                        status = await client.get_status(device.serial_number)
                        store.update(status)
                        print(
                            device.serial_number, "fresh:", status.is_fresh(), status.temperatures
                        )
                elif event.status is not None and store.update(event.status):
                    status = event.status
                    print(
                        status.identity.serial_number,
                        "fresh:",
                        status.is_fresh(),
                        status.temperatures,
                    )
                elif event.type == "disconnected":
                    print("Connection interrupted; retrying shortly.")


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
