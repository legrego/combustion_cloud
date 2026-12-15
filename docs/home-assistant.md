# Home Assistant integration notes

The library supplies account sessions, transport, immutable snapshots and stream
lifecycle events. Home Assistant owns configuration, credential persistence,
background task ownership, entity discovery, availability timers, and coordination
with Bluetooth. No library module imports Home Assistant.

## Setup and teardown

1. During a config flow, call `login` with the user's Combustion email/password.
   Save only the returned refresh token and the account ID. Show `AuthenticationError`
   as invalid credentials, and `CloudConnectionError`, `RateLimitError` and other
   errors as temporary or service problems, not as bad credentials.
2. During entry setup, inject `async_get_clientsession(hass)` and call `resume` with
   the saved refresh token. Use `on_token_update` to persist rotated refresh tokens
   with `hass.config_entries.async_update_entry`; the callback must not block or be `async`. It runs
   about hourly, usually with an unchanged refresh token. An entry update listener must
   not reload the entry for it.
3. Start one entry-owned task that consumes `events()`. On each `Connected` event, call
   `get_snapshot`, update linked-device discovery, and reconcile statuses. Catch
   `ApiError`, `CloudConnectionError` and `ProtocolError` from it and schedule another
   attempt; the live stream keeps working meanwhile. Use `DeviceStore.update` to reject
   stale REST responses after newer live events. Take another snapshot on
   `user_preferences_update` events, when linked devices may have changed.
4. On `AuthenticationError`, trigger the integration's reauthentication flow. The
   library deliberately does not retain passwords or retry revoked credentials.
5. Cancel and await the stream task on unload, then await `client.close()`. The
   injected HTTP session remains open. Work still in flight raises `ClientClosedError`,
   never `AuthenticationError`, and can't call `on_token_update`. An `aclosing` context
   releases the iterator if the integration stops consuming it before unloading.

Add `combustion_cloud` to `loggers` in the manifest. For diagnostics, pass `as_dict()`
output to `async_redact_data`, which does not look inside the models' own tuples.

Treat `PermissionDeniedError` separately from bad credentials. An inaccessible
individual device should not necessarily prevent all other account devices from
updating. Consumers decide that policy. Device removal comes from a newly fetched
account association list whose `skipped_associations` is 0, not from a missing live message.

## Availability and Bluetooth coexistence

The cloud may retain last-known data for weeks. Use source `sampled_at`, never local
receipt time or a successful API response, to decide whether readings are current.
Pass the integration's own timeout as `is_fresh(max_age)`, and widen `clock_skew` if
uploaders' clocks need it. Schedule an entry-owned expiry timer so entities become unavailable even when both
the device and stream go quiet. Do not delete stored firmware metadata merely
because the latest temperature sample is old.

Use `DeviceIdentity` as the shared identity: `DeviceIdentity.probe(probe.serial_number)`
matches a Bluetooth probe, and `identity.probe_serial` converts back. Keep cloud snapshots out
of `combustion_ble`'s connection planner: a cloud update is not a Bluetooth route.
Prefer fresh Bluetooth readings when both are present, while allowing cloud readings
to supply measurements when Bluetooth is unavailable. Compare source timestamps;
do not replace newer local measurements with delayed cloud snapshots.

SafeCook data is reported even when SafeCook is off, with a state of `NOT_SAFE`. Treat
SafeCook entities as having no value unless `food_safe_data.program_set` is true.

Probe alarms are reported for every sensor, set or not. Treat an alarm entity as having
no value unless `set` is true, and use `alarming` for whether it is sounding. Changing or
silencing an alarm still needs the Combustion app or Bluetooth.

Commands such as cooking targets, SafeCook configuration and alarm control must
still require an appropriate live Bluetooth route. Cloud availability must not make
Bluetooth-only controls appear available. A disconnected cloud stream need not make
an entity unavailable if fresh Bluetooth data still covers it.

The library does not choose HA unique IDs, impose polling intervals, or create
entities. Those remain integration decisions. Historical cook metadata is available
on demand; live measurements should use the single push connection rather than
per-entity polling.
