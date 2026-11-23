"""Verify observed data semantics, immutable snapshots and out-of-order updates."""

import json
import pickle
from copy import copy, deepcopy
from dataclasses import asdict
from datetime import UTC, datetime, timedelta

import pytest

from combustion_cloud import (
    Account,
    CloudEvent,
    DeviceIdentity,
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
    status = DeviceStatus.from_data(status_data)
    assert status.is_fresh(now=now)
    assert not status.is_fresh(now=now, clock_skew=timedelta(seconds=5))
    assert not status.is_fresh(now=now - timedelta(minutes=2))
    with pytest.raises(ValueError):
        status.is_fresh(timedelta(0))
    with pytest.raises(ValueError):
        status.is_fresh(clock_skew=timedelta(seconds=-1))


@pytest.mark.parametrize(
    "value", [123, "", "invalid", "2026-01-01", "2026-01-01T00:00:00", "0001-01-01T00:00:00+05:00"]
)
def test_unusable_timestamps_do_not_lose_the_reading(status_data, value):
    assert timestamp(value) is None
    status_data["collected_timestamp"] = value
    status = DeviceStatus.from_data(status_data)
    assert status.sampled_at is None
    assert status.virtual_temperature("core") == 21
    assert not status.is_fresh()


@pytest.mark.parametrize("seconds", [131071, -1, float("inf"), None, True])
def test_invalid_prediction_countdowns(seconds):
    assert (
        Prediction.from_data(
            {
                "prediction_state": "PREDICTING",
                "prediction_mode": "TIME_TO_REMOVAL",
                "prediction_type": "REMOVAL",
                "raw_prediction_seconds": seconds,
            }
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
    assert status.prediction.remaining_seconds is None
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
    "payload,skipped", [({"associations": None}, 0), ({}, 0), ({"associations": [1, {}]}, 2)]
)
def test_unusable_associations_do_not_fail_the_account(payload, skipped):
    account = Account.from_data(
        {"associations": None, **payload}
        if not skipped
        else {
            "associations": [
                *payload["associations"],
                {"serial_number": "C0FFEE01", "type": "PROBE"},
            ]
        },
        "private",
    )
    assert account.skipped_associations == skipped
    assert len(account.devices) == (1 if skipped else 0)
    with pytest.raises(ProtocolError):
        Account.from_data({"associations": {}}, "private")


def test_malformed_event_and_history():
    for data in (
        {"type": "probe_status_update", "data": {}},
        {"type": "probe_status_update", "data": {"device_serial_number": "X", "temperatures": 1}},
        {"type": "unknown", "data": []},
        {"type": "unknown", "data": None},
        {"type": "unknown", "timestamp": 1763900000, "data": {}},
    ):
        event = CloudEvent.from_data(data)
        assert event.status is None
        assert event.raw["type"] == data["type"]
    with pytest.raises(ProtocolError):
        CloudEvent.from_data({"message": "Internal server error", "connectionId": "x"})
    with pytest.raises(ProtocolError):
        SessionPage.from_data({"sessions": [None], "page": 1, "total_pages": 1})
    with pytest.raises(ProtocolError):
        SessionPage.from_data({"sessions": [], "page": "one", "total_pages": 1})


@pytest.mark.parametrize("mode", ["TIME_TO_REMOVAL", "REMOVAL_AND_RESTING", "NONE", "FUTURE"])
@pytest.mark.parametrize("kind", ["REMOVAL", "RESTING", "NONE", "FUTURE"])
@pytest.mark.parametrize(
    "state,expected",
    [
        ("PROBE_NOT_INSERTED", None),
        ("PROBE_INSERTED", None),
        ("COOKING", None),
        ("PREDICTING", 90),
        ("REMOVAL_PREDICTION_DONE", 0),
        ("FUTURE", None),
    ],
)
def test_countdown_follows_combustion_ble(mode, kind, state, expected):
    prediction = Prediction.from_data(
        {
            "prediction_state": state,
            "prediction_mode": mode,
            "prediction_type": kind,
            "raw_prediction_seconds": 90,
        }
    )
    active = mode in ("TIME_TO_REMOVAL", "REMOVAL_AND_RESTING") and kind in ("REMOVAL", "RESTING")
    assert prediction.remaining_seconds == (expected if active else None)


def test_safecook_fields(status_data):
    status = DeviceStatus.from_data(status_data)
    program, progress = status.food_safe_data, status.food_safe_status
    assert (program.mode, program.product_type, program.serving) == (
        "INTEGRATED",
        "POULTRY",
        "IMMEDIATELY",
    )
    assert program.raw["future_program_field"] == "kept"
    criteria = program.completion_criteria
    assert (
        criteria.threshold_temperature,
        criteria.z_value,
        criteria.reference_temperature,
        criteria.d_value,
        criteria.target_log_reduction,
    ) == (73.9, 5.5, 70.0, 0.5, 7.0)
    assert (
        progress.state,
        progress.log_reduction,
        progress.seconds_above_threshold,
        progress.sequence_number,
    ) == ("NOT_SAFE", 0.0, 0, 42)
    assert type(progress.seconds_above_threshold) is int


@pytest.mark.parametrize("key", ["food_safe_data", "food_safe_status"])
@pytest.mark.parametrize("value", [None, {}, [], "text", {"mode": "SIMPLIFIED", "state": 1}])
def test_unusable_safecook_data_is_unknown_and_keeps_the_reading(status_data, key, value):
    status_data[key] = value
    status = DeviceStatus.from_data(status_data)
    assert getattr(status, key) is None
    assert status.virtual_temperature("core") == 21
    del status_data[key]
    assert getattr(DeviceStatus.from_data(status_data), key) is None


def test_safecook_completion_criteria_are_never_filled_in(status_data):
    program = status_data["food_safe_data"]
    program["future"] = program["serving"] = "FUTURE_SERVING"
    program["completion_criteria"] = None
    data = DeviceStatus.from_data(status_data).food_safe_data
    assert data.completion_criteria is None
    assert data.serving == "FUTURE_SERVING"
    program["completion_criteria"] = {"z_value": 5.5}
    data = DeviceStatus.from_data(status_data).food_safe_data
    assert data.completion_criteria is None
    assert data.raw["completion_criteria"] == {"z_value": 5.5}


OFF = {
    "mode": "SIMPLIFIED",
    "product_type": "DEFAULT",
    "serving": "IMMEDIATELY",
    "completion_criteria": None,
}


def test_safecook_turned_off_is_not_a_program(status_data):
    assert DeviceStatus.from_data(status_data).food_safe_data.program_set
    status_data["food_safe_data"] = OFF  # As captured from a live account.
    status = DeviceStatus.from_data(status_data)
    assert not status.food_safe_data.program_set
    # Progress is still reported, as NOT_SAFE.
    assert status.food_safe_status.state == "NOT_SAFE"


@pytest.mark.parametrize(
    "change",
    [
        {"mode": "INTEGRATED"},
        {"mode": "FUTURE_MODE"},
        {"product_type": "ANY_POULTRY"},
        {"product_type": "HAM_COOKED_AND_REHEATED", "serving": "COOK_AND_CHILL"},
        {"serving": "COOK_AND_CHILL"},
        {"completion_criteria": {"z_value": 5.5}},
        {"completion_criteria": "unusable"},
    ],
)
def test_safecook_programs_resembling_off_are_set(status_data, change):
    status_data["food_safe_data"] = {**OFF, **change}
    assert DeviceStatus.from_data(status_data).food_safe_data.program_set


def test_upload_spellings_are_not_read(status_data):
    criteria = status_data["food_safe_data"]["completion_criteria"]
    criteria["selected_threshold_ref_temp"] = criteria.pop("select_thresh_ref_temp")
    assert DeviceStatus.from_data(status_data).food_safe_data.completion_criteria is None


def test_future_sample_neither_blocks_nor_replaces_believable_samples(status_data):
    believable = DeviceStatus.from_data(status_data)
    ahead = datetime.now(UTC) + timedelta(days=1)
    future = DeviceStatus.from_data({**status_data, "collected_timestamp": ahead.isoformat()})
    store = DeviceStore()
    assert store.update(future)
    assert store.update(believable)
    assert not store.update(future)
    assert store.devices[believable.identity] is believable
    # Uploaders within the tolerance are ordered as usual.
    close = datetime.now(UTC) + timedelta(seconds=30)
    assert store.update(
        DeviceStatus.from_data({**status_data, "collected_timestamp": close.isoformat()})
    )


def test_store_can_forget_devices(status_data):
    store = DeviceStore()
    status = DeviceStatus.from_data(status_data)
    store.update(status)
    assert store.remove(status.identity)
    assert not store.remove(status.identity)
    assert not store.devices


def test_probe_identity_matches_combustion_ble():
    identity = DeviceIdentity.probe(0x0012BEEF)
    assert identity == DeviceIdentity("0012BEEF", "PROBE")
    assert identity.probe_serial == 0x0012BEEF
    assert identity == DeviceIdentity.from_data({"serial_number": "0012beef", "type": "PROBE"})
    assert DeviceIdentity("0012BEEF", "GAUGE").probe_serial is None
    assert DeviceIdentity("not-hex!", "PROBE").probe_serial is None
    for serial in (-1, 1 << 32):
        with pytest.raises(ValueError):
            DeviceIdentity.probe(serial)


@pytest.mark.parametrize("product", ["PROBE", "GAUGE", "ENGINE"])
def test_pushed_status_without_a_product_type_uses_the_event_type(product):
    event = CloudEvent.from_data(
        {"type": f"{product.lower()}_status_update", "data": {"device_serial_number": "SN1"}}
    )
    assert event.status.identity == DeviceIdentity("SN1", product)


def test_models_convert_copy_and_hash(status_data):
    status = DeviceStatus.from_data(status_data)
    plain = json.loads(json.dumps(status.as_dict()))
    assert plain["raw"] == status_data
    assert plain["identity"] == {"serial_number": "C0FFEE01", "product_type": "PROBE"}
    assert plain["sampled_at"] == status.sampled_at.isoformat()
    account = Account.from_data({"associations": [{"serial_number": "A", "type": "PROBE"}]}, "u")
    assert account.as_dict()["raw"]["associations"] == [{"serial_number": "A", "type": "PROBE"}]
    assert deepcopy(status) == status
    assert copy(status.raw) is status.raw
    assert pickle.loads(pickle.dumps(status)) == status
    assert hash(status) == hash(deepcopy(status))
    assert asdict(status)["identity"]["serial_number"] == "C0FFEE01"
