# Home Assistant integration notes

The library supplies account sessions, transport, immutable snapshots and stream
lifecycle events. Home Assistant owns configuration, credential persistence,
background task ownership, entity discovery, availability timers, and coordination
with Bluetooth. No library module imports Home Assistant.

## Setup and teardown

1. During a config flow, call `login` with the user's Combustion email/password.
   Save only the returned refresh token and the account ID. Distinguish invalid
   credentials (`AuthenticationError`) from a failed network request (`ConnectionError`).
2. During entry setup, inject `async_get_clientsession(hass)` and call `resume` with
   the saved refresh token. Use `on_token_update` to persist rotated refresh tokens
   with `hass.config_entries.async_update_entry`; the callback must not block.
3. Start one entry-owned task that consumes `events()`. On each `connected` event,
   read `get_account`, update linked-device discovery, and reconcile REST snapshots.
   Use `DeviceStore.update` to reject stale REST responses after newer live events.
4. On `AuthenticationError`, trigger the integration's reauthentication flow. The
   library deliberately does not retain passwords or retry revoked credentials forever.
5. Cancel and await the stream task on unload, then await `client.close()`. The
   injected HTTP session remains open. An `aclosing` context releases the iterator
   if the integration stops consuming it before unloading the client.

Treat `PermissionDeniedError` separately from bad credentials. An inaccessible
individual device should not necessarily prevent all other account devices from
updating. Consumers decide that policy. Device removal comes from a newly fetched
account association list, not from a missing live message.

## Availability and Bluetooth coexistence

The cloud may retain last-known data for weeks. Use source `sampled_at`, never local
receipt time or a successful API response, to decide whether readings are current.
Schedule an entry-owned expiry timer so entities become unavailable even when both
the device and stream go quiet. Do not delete stored firmware metadata merely
because the latest temperature sample is old.

Use product type and serial number as the shared identity. Keep cloud snapshots out
of `combustion_ble`'s connection planner: a cloud update is not a Bluetooth route.
Prefer fresh Bluetooth readings when both are present, while allowing cloud readings
to supply measurements when Bluetooth is unavailable. Compare source timestamps;
do not replace newer local measurements with delayed cloud snapshots.

Commands such as cooking targets, SafeCook configuration and alarm control must
still require an appropriate live Bluetooth route. Cloud availability must not make
Bluetooth-only controls appear available. A disconnected cloud stream need not make
an entity unavailable if fresh Bluetooth data still covers it.

The library does not choose HA unique IDs, impose polling intervals, or create
entities. Those remain integration decisions. Historical cook metadata is available
on demand; live measurements should use the single push connection rather than
per-entity polling.
