"""Immutable cloud snapshots and timestamp-aware merging for any consumer."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from .exceptions import ProtocolError


class ProductType(StrEnum):
    """Known products. Parsers preserve unrecognized product types as strings."""

    PROBE = "PROBE"
    DISPLAY = "DISPLAY"
    BOOSTER = "CHARGER"
    GAUGE = "GAUGE"
    ENGINE = "ENGINE"


def freeze(value: Any) -> Any:
    """Recursively detach JSON data from mutable input containers."""
    if isinstance(value, Mapping):
        return MappingProxyType({key: freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(freeze(item) for item in value)
    return value


def timestamp(value: Any) -> datetime | None:
    """Parse an optional ISO timestamp, rejecting naive or malformed timestamps."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ProtocolError("Expected an ISO timestamp")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ProtocolError("Invalid ISO timestamp") from None
    if result.tzinfo is None:
        raise ProtocolError("Timestamp must include a timezone")
    return result.astimezone(UTC)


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


def product_type(value: Any) -> str:
    """Normalize status/association strings and the history API's numeric types."""
    # Only the numeric PROBE mapping has been confirmed against a live account.
    if value == 1 and not isinstance(value, bool):
        return ProductType.PROBE.value
    return value if isinstance(value, str) and value else "UNKNOWN"


@dataclass(frozen=True, slots=True)
class DeviceIdentity:
    """Stable product type plus serial number, independent of transport address."""

    serial_number: str
    product_type: str

    @classmethod
    def from_data(cls, data: Mapping[str, Any]) -> DeviceIdentity:
        """Read either account associations or status payload identities."""
        serial = data.get("device_serial_number") or data.get("serial_number")
        if not isinstance(serial, str) or not serial:
            raise ProtocolError("Device identity is missing a serial number")
        return cls(serial, product_type(data.get("device_type") or data.get("type")))


@dataclass(frozen=True, slots=True)
class Account:
    """Account discovery result. Only associations are currently linked devices."""

    uid: str = field(repr=False)
    devices: tuple[DeviceIdentity, ...]
    raw: Mapping[str, Any] = field(repr=False)

    @classmethod
    def from_data(cls, data: Mapping[str, Any], uid: str) -> Account:
        """Keep unassociations in raw data, without discovering deleted devices."""
        associations = data.get("associations", [])
        if not isinstance(associations, list):
            raise ProtocolError("Account associations must be a list")
        devices = []
        for item in associations:
            if not isinstance(item, Mapping):
                raise ProtocolError("Invalid device association")
            devices.append(DeviceIdentity.from_data(item))
        return cls(uid, tuple(dict.fromkeys(devices)), freeze(data))


@dataclass(frozen=True, slots=True)
class Prediction:
    """Reported cooking state; no local countdown is invented for inactive predictions."""

    state: str | None
    mode: str | None
    type: str | None
    setpoint: float | None
    remaining_seconds: float | None

    @classmethod
    def from_data(cls, data: Mapping[str, Any]) -> Prediction:
        """Exclude the 17-bit invalid sentinel and predictions with no active type."""
        kind = _string(data.get("prediction_type"))
        seconds = _number(data.get("raw_prediction_seconds"))
        if kind in (None, "NONE") or seconds is None or not 0 <= seconds < 131071:
            seconds = None
        return cls(
            _string(data.get("prediction_state")),
            _string(data.get("prediction_mode")),
            kind,
            _number(data.get("set_point_temperature")),
            seconds,
        )


@dataclass(frozen=True, slots=True)
class FoodSafety:
    """SafeCook program and reported progress, without recomputing food safety."""

    mode: str | None
    product: str | None
    serving: str | None
    state: str | None
    log_reduction: float | None
    raw_program: Mapping[str, Any] = field(repr=False)
    raw_status: Mapping[str, Any] = field(repr=False)

    @classmethod
    def from_data(cls, data: Mapping[str, Any]) -> FoodSafety:
        """Preserve new SafeCook fields for consumers without losing typed basics."""
        program = data.get("food_safe_data") or {}
        status = data.get("food_safe_status") or {}
        if not isinstance(program, Mapping) or not isinstance(status, Mapping):
            raise ProtocolError("Invalid food safety payload")
        return cls(
            _string(program.get("mode")),
            _string(program.get("product_type")),
            _string(program.get("serving")),
            _string(status.get("state")),
            _number(status.get("log_reduction")),
            freeze(program),
            freeze(status),
        )


@dataclass(frozen=True, slots=True)
class DeviceStatus:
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
    food_safety: FoodSafety
    raw: Mapping[str, Any] = field(repr=False)

    @classmethod
    def from_data(
        cls,
        data: Mapping[str, Any],
        *,
        received_at: datetime | None = None,
    ) -> DeviceStatus:
        """Decode a REST or WebSocket snapshot. Enum strings stay forward-compatible."""
        temperatures = data.get("temperatures") or []
        selectors = data.get("virtual_sensors") or {}
        if not isinstance(temperatures, (list, tuple)) or not isinstance(selectors, Mapping):
            raise ProtocolError("Invalid temperature payload")
        return cls(
            DeviceIdentity.from_data(data),
            timestamp(data.get("collected_timestamp")),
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
            FoodSafety.from_data(data),
            freeze(data),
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
        now: datetime | None = None,
    ) -> bool:
        """Check source sample age, tolerating at most five seconds of clock skew."""
        if max_age.total_seconds() <= 0:
            raise ValueError("max_age must be positive")
        if self.sampled_at is None:
            return False
        age = (now or datetime.now(UTC)) - self.sampled_at
        return timedelta(seconds=-5) <= age <= max_age


@dataclass(frozen=True, slots=True)
class SessionPage:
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
class CloudEvent:
    """Stream lifecycle or server event; unknown server types retain their payload."""

    type: str
    timestamp: datetime | None
    data: Mapping[str, Any] = field(repr=False)
    status: DeviceStatus | None = None

    @classmethod
    def from_data(cls, data: Mapping[str, Any]) -> CloudEvent:
        """Decode live status messages without requiring a closed set of event types."""
        kind, payload = data.get("type"), data.get("data")
        if not isinstance(kind, str) or not isinstance(payload, Mapping):
            raise ProtocolError("Invalid WebSocket event")
        status = None
        if kind in ("probe_status_update", "gauge_status_update", "engine_status_update"):
            status = DeviceStatus.from_data(payload)
        return cls(kind, timestamp(data.get("timestamp")), freeze(payload), status)


class DeviceStore:
    """Optional timestamp-aware snapshot store; consumers own timers and availability UI."""

    def __init__(self) -> None:
        self._devices: dict[DeviceIdentity, DeviceStatus] = {}

    @property
    def devices(self) -> Mapping[DeviceIdentity, DeviceStatus]:
        """Expose a read-only view of current snapshots."""
        return MappingProxyType(self._devices)

    def update(self, status: DeviceStatus) -> bool:
        """Reject older samples, including stale REST snapshots after a live update."""
        previous = self._devices.get(status.identity)
        if previous is not None and previous.sampled_at is not None:
            if status.sampled_at is None or status.sampled_at < previous.sampled_at:
                return False
            if status.sampled_at == previous.sampled_at:
                if previous.published_at is not None and (
                    status.published_at is None or status.published_at <= previous.published_at
                ):
                    return False
        self._devices[status.identity] = status
        return True
