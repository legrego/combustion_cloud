# Changelog

## 0.1.0 — Unreleased

- Initial async, read-only MeatNet Cloud client.
- Email/password sign-in, refresh-token session restoration, coordinated renewal.
- Account-linked device discovery, status/preferences reads, and cook metadata.
- Live WebSocket events, reconnect/backoff and connection lifecycle notifications.
- Immutable typed snapshots, sample freshness and rejection of older updates.
- Shared aiohttp session support, credential-safe errors and explicit cancellation.
