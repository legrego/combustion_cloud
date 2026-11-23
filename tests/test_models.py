"""Verify observed data semantics, immutable snapshots and out-of-order updates."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest

from combustion_cloud import (
    Account,
    CloudEvent,
    DeviceStatus,
    DeviceStore,
    Prediction,
    ProtocolError,
    SessionPage,
)
from combustion_cloud.models import timestamp


def test_probe_status_semantics(status_data):
    status = DeviceStatus.from_data(status_data)
    assert status.identity.product_type == "PROBE"
    assert status.temperatures == tuple(range(21, 29))
    assert status.virtual_temperature("core") == 21
    assert status.virtual_temperature("surface") == 24
    assert status.virtual_temperature("ambient") == 28
    assert status.sample_period_ms == 5000
    assert status.prediction.remaining_seconds is None
    assert status.food_safety.product == "POULTRY"
    assert status.food_safety.state == "NOT_SAFE"
    assert status.is_fresh()


def test_immutable_detached_raw_data(status_data):
    status = DeviceStatus.from_data(status_data)
    status_data["future_field"]["samples"].append(3)
    assert status.raw["future_field"]["samples"] == (1, 2)
    with pytest.raises(TypeError):
        status.raw["future_field"]["new"] = True
    with pytest.raises(TypeError):
        status.virtual_sensors["virtual_core"] = "T8"


def test_old_snapshot_is_not_online(status_data):
    now = datetime.now(UTC)
    status_data["collected_timestamp"] = (now - timedelta(days=28)).isoformat()
    status_data["timestamp"] = now.isoformat()
    status = DeviceStatus.from_data(status_data, received_at=now)
    assert not status.is_fresh(now=now)
    assert status.is_fresh(timedelta(days=30), now=now)
    status_data.pop("collected_timestamp")
    assert not DeviceStatus.from_data(status_data).is_fresh()


def test_future_and_invalid_sample_times(status_data):
    now = datetime.now(UTC)
    status_data["collected_timestamp"] = (now + timedelta(seconds=20)).isoformat()
    assert not DeviceStatus.from_data(status_data).is_fresh(now=now)
    with pytest.raises(ValueError):
        DeviceStatus.from_data(status_data).is_fresh(timedelta(0))
    for value in (123, "invalid", "2026-01-01T00:00:00"):
        with pytest.raises(ProtocolError):
            timestamp(value)


@pytest.mark.parametrize("seconds", [131071, -1, float("inf"), None, True])
def test_invalid_prediction_countdowns(seconds):
    assert (
        Prediction.from_data(
            {"prediction_type": "REMOVAL", "raw_prediction_seconds": seconds}
        ).remaining_seconds
        is None
    )


def test_unknown_enums_are_preserved(status_data):
    status_data.update(
        device_type="NEW_PRODUCT",
        battery_status="FUTURE_STATE",
        prediction_type="FUTURE_PREDICTION",
        raw_prediction_seconds=123,
    )
    status = DeviceStatus.from_data(status_data)
    assert status.identity.product_type == "NEW_PRODUCT"
    assert status.battery_status == "FUTURE_STATE"
    assert status.prediction.type == "FUTURE_PREDICTION"
    assert status.prediction.remaining_seconds == 123
    event = CloudEvent.from_data({"type": "future_event", "data": {"value": [1]}})
    assert event.status is None
    assert event.data["value"] == (1,)


def test_stale_rest_data_cannot_replace_new_live_data(status_data):
    newer = DeviceStatus.from_data(status_data)
    old = deepcopy(status_data)
    old["collected_timestamp"] = (newer.sampled_at - timedelta(minutes=1)).isoformat()
    old["timestamp"] = (datetime.now(UTC) + timedelta(seconds=1)).isoformat()
    old["temperatures"][0] = 99
    store = DeviceStore()
    assert store.update(newer)
    assert not store.update(DeviceStatus.from_data(old))
    assert not store.update(newer)
    old.pop("collected_timestamp")
    assert not store.update(DeviceStatus.from_data(old))
    assert store.devices[newer.identity].temperatures[0] == 21
    with pytest.raises(TypeError):
        store.devices[newer.identity] = newer


def test_associations_ignore_deleted_devices_and_deduplicate():
    association = {"serial_number": "FAKE", "type": "PROBE"}
    account = Account.from_data(
        {
            "associations": [association, association],
            "unassociations": [{"serial_number": "OLD", "type": "PROBE"}],
        },
        "private",
    )
    assert len(account.devices) == 1
    assert account.devices[0].product_type == "PROBE"
    assert "private" not in repr(account)


@pytest.mark.parametrize(
    "payload", [{"associations": {}}, {"associations": [1]}, {"associations": [{}]}]
)
def test_invalid_associations(payload):
    with pytest.raises(ProtocolError):
        Account.from_data(payload, "private")


def test_malformed_event_and_history():
    for data in ({"type": "probe_status_update", "data": {}}, {"type": "unknown", "data": []}):
        with pytest.raises(ProtocolError):
            CloudEvent.from_data(data)
    with pytest.raises(ProtocolError):
        SessionPage.from_data({"sessions": [None], "page": 1, "total_pages": 1})
    with pytest.raises(ProtocolError):
        SessionPage.from_data({"sessions": [], "page": "one", "total_pages": 1})
