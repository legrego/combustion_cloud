"""Immutable cloud snapshots and timestamp-aware merging for any consumer."""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from types import MappingProxyType
from typing import Any, TypeAlias

from .exceptions import CombustionCloudError, ProtocolError
from .frozen import FrozenDict, freeze, thaw

_LOGGER = logging.getLogger(__name__)

UNKNOWN_PRODUCT = "UNKNOWN"
DEFAULT_CLOCK_SKEW = timedelta(minutes=1)
"""How far ahead of the local clock a sample time may be before it is not believed.

Sample times come from whichever phone or WiFi accessory uploaded the reading.
"""

_PROBE_SERIAL = re.compile(r"[0-9A-Fa-f]{8}")
_INVALID_PREDICTION_SECONDS = 131071


class ProductType(StrEnum):
    """Known products. Parsers preserve unrecognized product types as strings."""

    PROBE = "PROBE"
    DISPLAY = "DISPLAY"
    BOOSTER = "CHARGER"
    GAUGE = "GAUGE"
    ENGINE = "ENGINE"


STATUS_EVENTS: Mapping[str, ProductType] = {
    "probe_status_update": ProductType.PROBE,
    "gauge_status_update": ProductType.GAUGE,
    "engine_status_update": ProductType.ENGINE,
}


class _Model:
    """Shared conversion for the frozen dataclasses below."""

    __slots__ = ()

    def as_dict(self) -> dict[str, Any]:
        """Return plain, JSON-compatible data for storage or diagnostics.

        The result includes raw payloads, with account and device identifiers. Redact it
        before sharing.
        """
        return {item.name: thaw(getattr(self, item.name)) for item in fields(self)}  # type: ignore[arg-type]


def timestamp(value: Any, name: str = "timestamp") -> datetime | None:
    """Parse an ISO timestamp with a timezone. Anything else is unknown, not a fatal error."""
    if value is None:
        return None
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if result.tzinfo is not None:
            return result.astimezone(UTC)
    except (AttributeError, TypeError, ValueError, OverflowError):
        pass
    _LOGGER.debug("Ignoring unusable %s of type %s", name, type(value).__name__)
    return None


def _string(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _number(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            result = float(value)
            return result if math.isfinite(result) else None
        except OverflowError:
            return None
    return None


def _integer(value: Any) -> int | None:
    number = _number(value)
    return int(number) if number is not None and number.is_integer() else None


def product_type(value: Any) -> str:
    """Normalize status/association strings and the history API's numeric types."""
    # Only the numeric PROBE mapping has been confirmed against a live account.
    if value == 1 and not isinstance(value, bool):
        return ProductType.PROBE.value
    return value if isinstance(value, str) and value else UNKNOWN_PRODUCT


def canonical_serial(value: str) -> str:
    """Return the spelling the cloud uses: probe serials are 8 uppercase hex digits.

    Serials in any other form, such as other products', are returned unchanged.
    """
    return value.upper() if _PROBE_SERIAL.fullmatch(value) else value


@dataclass(frozen=True, slots=True)
class DeviceIdentity(_Model):
    """Stable product type plus serial number, independent of transport address."""

    serial_number: str
    """For probes, the 8 uppercase hex digits printed on the probe. This is the same text as
    ``combustion_ble``'s ``Probe.serial_number_string``."""
    product_type: str

    @classmethod
    def probe(cls, serial_number: int) -> DeviceIdentity:
        """Identify a probe by its numeric serial, as ``combustion_ble`` reports it."""
        if not 0 <= serial_number <= 0xFFFFFFFF:
            raise ValueError("Probe serial numbers are 32-bit unsigned integers")
        return cls(f"{serial_number:08X}", ProductType.PROBE.value)

    @property
    def probe_serial(self) -> int | None:
        """A probe's numeric serial, matching ``combustion_ble``'s ``Probe.serial_number``."""
        if self.product_type == ProductType.PROBE and _PROBE_SERIAL.fullmatch(self.serial_number):
            return int(self.serial_number, 16)
        return None

    @classmethod
    def from_data(
        cls, data: Mapping[str, Any], *, default_type: str = UNKNOWN_PRODUCT
    ) -> DeviceIdentity:
        """Read either account associations or status payload identities.

        ``default_type`` applies when the payload doesn't state a recognizable product type.
        """
        serial = data.get("device_serial_number") or data.get("serial_number")
        if not isinstance(serial, str) or not serial:
            raise ProtocolError("Device identity is missing a serial number")
        kind = product_type(data.get("device_type") or data.get("type"))
        return cls(canonical_serial(serial), default_type if kind == UNKNOWN_PRODUCT else kind)


@dataclass(frozen=True, slots=True)
class Account(_Model):
    """Account discovery result. Only associations are currently linked devices."""

    uid: str = field(repr=False)
    devices: tuple[DeviceIdentity, ...]
    raw: Mapping[str, Any] = field(repr=False)
    skipped_associations: int = 0
    """Associations that could not be read. When this is not 0, a device's absence from
    ``devices`` does not mean it was unlinked."""

    @classmethod
    def from_data(cls, data: Mapping[str, Any], uid: str) -> Account:
        """Keep unassociations in raw data, without discovering deleted devices."""
        associations = data.get("associations")
        if associations is None:
            associations = []
        if not isinstance(associations, (list, tuple)):
            raise ProtocolError("Account associations must be a list")
        devices = []
        skipped = 0
        for item in associations:
            try:
                if not isinstance(item, Mapping):
                    raise ProtocolError("Device association is not an object")
                devices.append(DeviceIdentity.from_data(item))
            except ProtocolError as error:
                skipped += 1
                _LOGGER.debug("Skipping a device association: %s", error)
        return cls(uid, tuple(dict.fromkeys(devices)), freeze(data), skipped)


@dataclass(frozen=True, slots=True)
class Prediction(_Model):
    """Reported cooking state; no local countdown is invented for inactive predictions.

    Temperatures are Celsius, as the probe reported them when the sample was taken.
    """

    state: str | None
    mode: str | None
    type: str | None
    setpoint: float | None
    remaining_seconds: int | None
    """Seconds remaining when the sample was taken, following ``combustion_ble``: only while
    ``PREDICTING``, 0 once removal is done, and otherwise ``None``."""
    heat_start_temperature: float | None = None
    """Core temperature from which the prediction measures progress."""
    estimated_core_temperature: float | None = None
    """The probe's estimate of the true core temperature (``estimated_core_c``), which can
    differ from the virtual core sensor's reading."""
    percent_through_cook: int | None = None
    """Progress from :attr:`heat_start_temperature` to :attr:`setpoint`, 0–100, following
    ``combustion_ble``: set only in a removal mode while the setpoint is above the start.
    It measures temperature, not elapsed time."""

    @classmethod
    def from_data(cls, data: Mapping[str, Any]) -> Prediction:
        """Exclude the 17-bit invalid sentinel and anything but an active prediction."""
        state = _string(data.get("prediction_state"))
        mode = _string(data.get("prediction_mode"))
        kind = _string(data.get("prediction_type"))
        setpoint = _number(data.get("set_point_temperature"))
        start = _number(data.get("heat_start_temperature"))
        core = _number(data.get("estimated_core_c"))
        active = mode in ("TIME_TO_REMOVAL", "REMOVAL_AND_RESTING")
        seconds: int | None = None
        if active and kind in ("REMOVAL", "RESTING"):
            if state == "PREDICTING":
                raw = _number(data.get("raw_prediction_seconds"))
                if raw is not None and 0 <= raw < _INVALID_PREDICTION_SECONDS:
                    seconds = int(raw)
            elif state == "REMOVAL_PREDICTION_DONE":
                seconds = 0
        progress: int | None = None
        if active and setpoint is not None and start is not None and core is not None:
            if setpoint > start:
                ratio = 100 * (core - start) / (setpoint - start)
                if math.isfinite(ratio):  # Extreme values can overflow.
                    progress = max(0, min(100, int(ratio)))
        return cls(state, mode, kind, setpoint, seconds, start, core, progress)


@dataclass(frozen=True, slots=True)
class CompletionCriteria(_Model):
    """Parameters of a SafeCook program. Temperatures and the Z-value are Celsius."""

    threshold_temperature: float
    """Selected threshold reference temperature (``select_thresh_ref_temp``)."""
    z_value: float
    reference_temperature: float
    d_value: float
    """D-value at the reference temperature (``dvalue_at_rt``)."""
    target_log_reduction: float
    raw: Mapping[str, Any] = field(repr=False)

    @classmethod
    def from_data(cls, data: Any) -> CompletionCriteria | None:
        """Read complete criteria. Missing or invalid values are never filled in."""
        if data is None:
            return None
        if isinstance(data, Mapping):
            threshold = _number(data.get("select_thresh_ref_temp"))
            z_value = _number(data.get("z_value"))
            reference = _number(data.get("ref_temp"))
            d_value = _number(data.get("dvalue_at_rt"))
            target = _number(data.get("target_log_reduction"))
            if (
                threshold is not None
                and z_value is not None
                and reference is not None
                and d_value is not None
                and target is not None
            ):
                return cls(threshold, z_value, reference, d_value, target, freeze(data))
        _LOGGER.debug("Ignoring incomplete SafeCook completion_criteria")
        return None


@dataclass(frozen=True, slots=True)
class FoodSafeData(_Model):
    """A probe's SafeCook program. Unfamiliar strings are preserved.

    Probes report a program even when SafeCook is off; check :attr:`program_set` before using
    the rest, or a probe's ``FoodSafeStatus``.
    """

    mode: str
    product_type: str
    serving: str
    completion_criteria: CompletionCriteria | None
    raw: Mapping[str, Any] = field(repr=False)

    @property
    def program_set(self) -> bool:
        """Whether the probe has a SafeCook program.

        ``False`` only for what the cloud reports when SafeCook is turned off in the app:
        Simplified mode with the Default product, served immediately, without criteria. The
        same program is all zeros over Bluetooth.
        """
        return (self.mode, self.product_type, self.serving) != (
            "SIMPLIFIED",
            "DEFAULT",
            "IMMEDIATELY",
        ) or self.raw.get("completion_criteria") is not None  # Unusable criteria aren't off.

    @classmethod
    def from_data(cls, data: Any) -> FoodSafeData | None:
        """Read a reported program; ``None`` when absent, null or unusable."""
        if data is None:
            return None
        if isinstance(data, Mapping):
            mode = _string(data.get("mode"))
            product = _string(data.get("product_type"))
            serving = _string(data.get("serving"))
            if mode is not None and product is not None and serving is not None:
                criteria = CompletionCriteria.from_data(data.get("completion_criteria"))
                return cls(mode, product, serving, criteria, freeze(data))
        _LOGGER.debug("Ignoring unusable food_safe_data")
        return None


@dataclass(frozen=True, slots=True)
class FoodSafeStatus(_Model):
    """Reported SafeCook progress, without recomputing or inferring food safety."""

    state: str
    log_reduction: float
    seconds_above_threshold: int
    sequence_number: int
    """Log sequence number of the status."""
    raw: Mapping[str, Any] = field(repr=False)

    @classmethod
    def from_data(cls, data: Any) -> FoodSafeStatus | None:
        """Read reported progress; ``None`` when absent, null or unusable."""
        if data is None:
            return None
        if isinstance(data, Mapping):
            state = _string(data.get("state"))
            log_reduction = _number(data.get("log_reduction"))
            seconds = _integer(data.get("seconds_above_threshold"))
            sequence = _integer(data.get("sequence_number"))
            if (
                state is not None
                and log_reduction is not None
                and seconds is not None
                and sequence is not None
            ):
                return cls(state, log_reduction, seconds, sequence, freeze(data))
        _LOGGER.debug("Ignoring unusable food_safe_status")
        return None


@dataclass(frozen=True, slots=True)
class AlarmStatus(_Model):
    """A reported high or low temperature alarm, like ``combustion_ble``'s ``AlarmStatus``.

    Alarms that are not set are reported too, with every flag false and a temperature of 0;
    turning an alarm off doesn't keep its temperature. Check :attr:`set` before using the
    rest.
    """

    set: bool
    """Whether the alarm is turned on."""
    tripped: bool
    """Whether the reading is past the alarm temperature: above it for a high alarm, below it
    for a low one. Silencing the alarm doesn't clear it; the reading moving back does."""
    alarming: bool
    """Whether the alarm is sounding. It stops when silenced in the app, or on its own once the
    reading moves back."""
    temperature: float | None
    """Alarm temperature in Celsius; ``None`` when unusable."""
    raw: Mapping[str, Any] = field(repr=False)

    @classmethod
    def from_data(cls, data: Any) -> AlarmStatus | None:
        """Read a reported alarm; ``None`` when it isn't an object with its three flags."""
        if isinstance(data, Mapping):
            is_set, tripped, alarming = data.get("set"), data.get("tripped"), data.get("alarming")
            if (
                isinstance(is_set, bool)
                and isinstance(tripped, bool)
                and isinstance(alarming, bool)
            ):
                temperature = _number(data.get("temperature"))
                return cls(is_set, tripped, alarming, temperature, freeze(data))
        _LOGGER.debug("Ignoring an unusable alarm status")
        return None


_NO_ALARMS: Mapping[str, AlarmStatus] = FrozenDict({})


def _alarms(data: Any, name: str) -> Mapping[str, AlarmStatus]:
    """Read alarms by sensor name, leaving out unusable ones."""
    if not isinstance(data, Mapping):
        if data is not None:
            _LOGGER.debug("Ignoring unusable %s", name)
        return _NO_ALARMS
    alarms = {sensor: AlarmStatus.from_data(item) for sensor, item in data.items()}
    return FrozenDict({sensor: alarm for sensor, alarm in alarms.items() if alarm is not None})


@dataclass(frozen=True, slots=True)
class DeviceStatus(_Model):
    """Device snapshot. A successful HTTP request alone does not imply freshness."""

    identity: DeviceIdentity
    sampled_at: datetime | None
    published_at: datetime | None
    received_at: datetime
    temperatures: tuple[float | None, ...]
    virtual_sensors: Mapping[str, Any]
    temperature: float | None
    firmware_version: str | None
    hardware_revision: str | None
    battery_status: str | None
    sample_period_ms: float | None
    prediction: Prediction
    food_safe_data: FoodSafeData | None
    food_safe_status: FoodSafeStatus | None
    raw: Mapping[str, Any] = field(repr=False)
    session_id: int | None = None
    """The cook session the sample belongs to."""
    high_alarms: Mapping[str, AlarmStatus] = _NO_ALARMS
    """High temperature alarms by sensor, as the payload names them: ``t1`` to ``t8``,
    ``virtual_core``, ``virtual_surface`` and ``virtual_ambient`` for probes."""
    low_alarms: Mapping[str, AlarmStatus] = _NO_ALARMS
    """Low temperature alarms, named as in :attr:`high_alarms`."""

    @classmethod
    def from_data(
        cls,
        data: Mapping[str, Any],
        *,
        received_at: datetime | None = None,
        default_type: str = UNKNOWN_PRODUCT,
    ) -> DeviceStatus:
        """Decode a REST or WebSocket snapshot. Enum strings stay forward-compatible."""
        temperatures = data.get("temperatures") or []
        selectors = data.get("virtual_sensors") or {}
        if not isinstance(temperatures, (list, tuple)):
            raise ProtocolError("Invalid temperatures in device status")
        if not isinstance(selectors, Mapping):
            raise ProtocolError("Invalid virtual_sensors in device status")
        return cls(
            DeviceIdentity.from_data(data, default_type=default_type),
            timestamp(data.get("collected_timestamp"), "collected_timestamp"),
            timestamp(data.get("timestamp")),
            received_at or datetime.now(UTC),
            tuple(_number(item) for item in temperatures),
            freeze(selectors),
            _number(data.get("temperature")),
            _string(data.get("firmware_version")),
            _string(data.get("hardware_revision")),
            _string(data.get("battery_status")),
            _number(data.get("sample_period")),
            Prediction.from_data(data),
            FoodSafeData.from_data(data.get("food_safe_data")),
            FoodSafeStatus.from_data(data.get("food_safe_status")),
            freeze(data),
            _integer(data.get("session_id")),
            _alarms(data.get("high_alarm_statuses"), "high_alarm_statuses"),
            _alarms(data.get("low_alarm_statuses"), "low_alarm_statuses"),
        )

    def virtual_temperature(self, sensor: str) -> float | None:
        """Resolve core, surface or ambient using the reported T1–T8 selector."""
        selector = self.virtual_sensors.get(f"virtual_{sensor}")
        if isinstance(selector, str) and len(selector) == 2 and selector[0] == "T":
            if selector[1] in "12345678":
                index = int(selector[1]) - 1
                if index < len(self.temperatures):
                    return self.temperatures[index]
        return None

    def is_fresh(
        self,
        max_age: timedelta = timedelta(seconds=30),
        *,
        clock_skew: timedelta = DEFAULT_CLOCK_SKEW,
        now: datetime | None = None,
    ) -> bool:
        """Check source sample age. ``clock_skew`` limits how far in the future it may be."""
        if max_age.total_seconds() <= 0:
            raise ValueError("max_age must be positive")
        if clock_skew.total_seconds() < 0:
            raise ValueError("clock_skew must not be negative")
        if self.sampled_at is None:
            return False
        age = (now or datetime.now(UTC)) - self.sampled_at
        return -clock_skew <= age <= max_age


@dataclass(frozen=True, slots=True)
class Snapshot(_Model):
    """The account's linked devices and each one's status, or why it could not be read."""

    account: Account
    statuses: Mapping[DeviceIdentity, DeviceStatus]
    errors: Mapping[DeviceIdentity, CombustionCloudError]

    def as_dict(self) -> dict[str, Any]:
        """Return plain data, listing statuses and errors by device."""
        return {
            "account": self.account.as_dict(),
            "statuses": [status.as_dict() for status in self.statuses.values()],
            "errors": [
                {"identity": identity.as_dict(), "error": type(error).__name__}
                for identity, error in self.errors.items()
            ],
        }


@dataclass(frozen=True, slots=True)
class SessionPage(_Model):
    """One page of cook metadata; historical sample downloads are not yet implemented."""

    sessions: tuple[Mapping[str, Any], ...] = field(repr=False)
    page: int
    total_pages: int
    raw: Mapping[str, Any] = field(repr=False)

    @classmethod
    def from_data(cls, data: Mapping[str, Any]) -> SessionPage:
        """Decode the verified sessions-list response."""
        sessions = data.get("sessions")
        page, total = data.get("page"), data.get("total_pages")
        if not isinstance(sessions, list) or not all(isinstance(s, dict) for s in sessions):
            raise ProtocolError("Invalid sessions list")
        if type(page) is not int or type(total) is not int:
            raise ProtocolError("Invalid session pagination")
        return cls(tuple(freeze(s) for s in sessions), page, total, freeze(data))


@dataclass(frozen=True, slots=True)
class Connected(_Model):
    """The live stream connected. Read a snapshot: none is sent over the stream."""

    at: datetime


@dataclass(frozen=True, slots=True)
class Disconnected(_Model):
    """The live stream was interrupted and reconnects after ``retry_after`` seconds."""

    at: datetime
    reason: str
    """Description without URLs, tokens or server text."""
    retry_after: float


@dataclass(frozen=True, slots=True)
class CloudEvent(_Model):
    """A server message. Unknown types, and payloads that can't be read, are kept in raw."""

    type: str
    timestamp: datetime | None
    data: Mapping[str, Any] = field(repr=False)
    """The payload when it is an object, and otherwise empty."""
    status: DeviceStatus | None
    """Set for device status updates that could be read."""
    raw: Mapping[str, Any] = field(repr=False)

    @classmethod
    def from_data(cls, data: Mapping[str, Any]) -> CloudEvent:
        """Decode a message without requiring a closed set of event types or payloads."""
        kind, payload = data.get("type"), data.get("data")
        if not isinstance(kind, str):
            raise ProtocolError("WebSocket message has no type")
        status = None
        if isinstance(payload, Mapping) and (default_type := STATUS_EVENTS.get(kind)):
            try:
                # Gauge and Engine payloads don't state their product type.
                status = DeviceStatus.from_data(payload, default_type=default_type.value)
            except ProtocolError as error:
                _LOGGER.debug("Ignoring the status in %s: %s", kind, error)
        return cls(
            kind,
            timestamp(data.get("timestamp")),
            freeze(payload if isinstance(payload, Mapping) else {}),
            status,
            freeze(data),
        )


StreamEvent: TypeAlias = Connected | Disconnected | CloudEvent


class DeviceStore:
    """Optional timestamp-aware snapshot store; consumers own timers and availability UI."""

    def __init__(self, *, clock_skew: timedelta = DEFAULT_CLOCK_SKEW) -> None:
        self._devices: dict[DeviceIdentity, DeviceStatus] = {}
        self._clock_skew = clock_skew

    @property
    def devices(self) -> Mapping[DeviceIdentity, DeviceStatus]:
        """Expose a read-only view of current snapshots."""
        return MappingProxyType(self._devices)

    def remove(self, identity: DeviceIdentity) -> bool:
        """Forget a device, such as one no longer linked. Return whether it was present."""
        return self._devices.pop(identity, None) is not None

    def update(self, status: DeviceStatus) -> bool:
        """Reject older samples, including stale REST snapshots after a live update.

        A sample from an uploader whose clock is ahead never blocks believable samples, and
        never replaces one.
        """
        previous = self._devices.get(status.identity)
        if previous is not None and self._supersedes(previous, status):
            return False
        self._devices[status.identity] = status
        return True

    def _is_future(self, status: DeviceStatus) -> bool:
        return (
            status.sampled_at is not None
            and status.sampled_at - status.received_at > self._clock_skew
        )

    def _supersedes(self, previous: DeviceStatus, status: DeviceStatus) -> bool:
        """Whether the stored snapshot should be kept over a new one."""
        if previous.sampled_at is None:
            return False
        if status.sampled_at is None:
            return True
        if self._is_future(previous) != self._is_future(status):
            return self._is_future(status)
        if status.sampled_at != previous.sampled_at:
            return status.sampled_at < previous.sampled_at
        return previous.published_at is not None and (
            status.published_at is None or status.published_at <= previous.published_at
        )
