# Changelog

## Unreleased

- Initial async, read-only MeatNet Cloud client.
- Email/password sign-in, refresh-token session restoration, coordinated renewal.
- Account-linked device discovery, status/preferences reads, and cook metadata.
- `get_snapshot()` reads every linked device, reporting the ones that fail individually.
- Live WebSocket events, reconnect/backoff and connection lifecycle notifications.
- Immutable typed snapshots, sample freshness and rejection of older updates.
- Typed SafeCook programs and progress, with `program_set` for SafeCook turned off; countdowns that follow `combustion_ble`.
- Device identities that match `combustion_ble` probe serial numbers.
- Shared aiohttp session support, credential-safe errors and explicit cancellation.
