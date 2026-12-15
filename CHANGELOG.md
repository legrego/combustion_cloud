# Changelog

## Unreleased

## [v0.2.0](https://github.com/legrego/combustion_cloud/releases/tag/v0.2.0) - 2026-12-15

- `Prediction` reports the estimated core temperature and heat start temperature, and calculates percent through cook as `combustion_ble` does.
- `DeviceStatus.high_alarms` and `low_alarms` report probe temperature alarms by sensor, as `AlarmStatus` values.
- `DeviceStatus.session_id` identifies the cook a sample belongs to.
- `scripts/live_check.py --only alarms` captures how a real probe alarm is reported. Each check writes its own report file by default.

## [v0.1.0](https://github.com/legrego/combustion_cloud/releases/tag/v0.1.0) - 2026-11-23

- Initial async, read-only MeatNet Cloud client.
- Email/password sign-in, refresh-token session restoration, coordinated renewal.
- Account-linked device discovery, status/preferences reads, and cook metadata.
- `get_snapshot()` reads every linked device, reporting the ones that fail individually.
- Live WebSocket events, reconnect/backoff and connection lifecycle notifications.
- Immutable typed snapshots, sample freshness and rejection of older updates.
- Typed SafeCook programs and progress, with `program_set` for SafeCook turned off; countdowns that follow `combustion_ble`.
- Device identities that match `combustion_ble` probe serial numbers.
- Shared aiohttp session support, credential-safe errors and explicit cancellation.
