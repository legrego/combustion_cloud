# Protocol evidence and scope

Research reference: Android app v3.3.17 (package `inc.combustion.app`), followed by
an authenticated, read-only probe capture on 2026-11-23. The service is undocumented
and may change. The APK, raw account capture, and user-specific identifiers are not
included in this repository. Test fixtures are synthetic.

## Verified operations

Firebase Authentication's email/password REST sign-in and refresh-token exchange
both succeeded. Two explicit exchanges returned ID tokens with a stated 3600-second
lifetime, and subsequent API reads/WebSocket handshakes accepted those sessions.
This does not establish natural-expiry behavior; recovery paths also have automated tests.
Public project configuration: `combustion-production-apps`. The packaged Firebase
API key identifies the application and does not authorize account access by itself.
Reference: https://firebase.google.com/docs/reference/rest/auth

HTTP origin: `https://data-api.combustion.inc`. Read requests authenticate with
`Authorization: Bearer <Firebase ID token>`. Paths observed and tested:

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/v1/user_preferences/{uid}` | Linked-device associations and user preferences |
| GET | `/v1/users/{uid}/devices/{serial}/status` | Last-known device status |
| GET | `/v1/users/{uid}/devices/{serial}/preferences` | Device metadata and preferences |
| GET | `/v1/sessions` | Paginated cook metadata |

All 27 reads in the initial capture returned HTTP 200. No app-identification headers
were necessary. The app sends `CI-WebSocket-Id` when known; the capture also used
that header successfully for snapshots while the corresponding socket was open.

Associations contain `serial_number` and `type: "PROBE"`. Status contains
`device_serial_number` and `device_type: "PROBE"`. Cook metadata uses numeric
`device_type: 1`. These are deliberately normalized without assuming undocumented
numeric mappings for other products. `unassociations` are not current devices.

WebSocket origin: `wss://data-ws.combustion.inc/`, query `token=<Firebase ID token>`.
No application subscription message was needed in the capture. The envelope has
`type`, `timestamp`, `data`, and optional `connectionId`. Probe events use
`probe_status_update`. Other types found in the app include `gauge_status_update`,
`engine_status_update`, `user_preferences_update`, `probe_preferences_update`,
`gauge_preferences_update`, and `engine_preferences_update`.

Two connections received 14 live probe messages. Median within-connection interval
was 4.999 seconds (range 4.771–5.373 seconds). One probe was live; three probes were
discoverable. There was no observed immediate bootstrap message, so consumers must
read initial snapshots and reconcile again after a reconnect.

## Data semantics observed

- `collected_timestamp` is the sample's collection timestamp. `timestamp` is later.
  HTTP snapshots included one sample roughly 28 days old. HTTP success does not
  establish online state.
- `sample_period: 5000` agrees with five-second live sampling; the unit is milliseconds.
- `temperatures` has eight Celsius values for probes. `virtual_sensors` selects
  channels using strings such as `T1`, `T4`, `T8`.
- Status includes firmware/hardware revisions, battery strings, prediction state,
  mode, type, target, raw predicted seconds, SafeCook program/progress, and alarm state.
- The observed idle prediction type was `NONE` and raw seconds were `131071`.
  This must not become a 36-hour countdown. An actual active cooking prediction
  still needs live validation.
- Unknown enum strings and fields must survive parsing. Frozen raw mappings retain
  data that the typed convenience properties do not yet interpret.

## Unverified or excluded

Gauge/Engine live data, active predictions/SafeCook progress, natural authentication
expiry, extended disconnect recovery, and long-duration cloud/Bluetooth coexistence
still need live testing. Automated fake-service tests are not presented as hardware
verification. Session sample downloads (`/v1/session_data`) are visible in the app but
are not implemented here; only the verified cook-metadata list is supported.

The app's POST status/history routes upload readings observed locally. They are
not evidence of remote physical-device control. This client implements no cloud
commands, firmware installation, association changes or account administration.
