"""The live alarm check must follow an alarm's states without recording readings."""

import asyncio
import json
from copy import deepcopy

import pytest

import scripts.live_check as live_check
from combustion_cloud import Account, CloudEvent, DeviceStatus, Snapshot

UNSET = {"set": False, "tripped": False, "alarming": False, "temperature": 0}


def core_alarm(is_set, tripped, alarming):
    return {"set": is_set, "tripped": tripped, "alarming": alarming, "temperature": 24}


class FakeClient:
    """Serves the probe's current payload as one live event and as its stored status."""

    def __init__(self, data):
        self.data = data

    def status(self):
        return DeviceStatus.from_data(deepcopy(self.data))

    async def get_snapshot(self):
        account = Account.from_data(
            {
                "associations": [
                    {"serial_number": self.data["device_serial_number"], "type": "PROBE"}
                ]
            },
            "uid",
        )
        return Snapshot(account, {self.status().identity: self.status()}, {})

    async def get_status(self, identity):
        return self.status()

    async def events(self):
        yield CloudEvent.from_data({"type": "probe_status_update", "data": deepcopy(self.data)})
        await asyncio.sleep(3600)


def phase(status_data, alarm, temperatures):
    data = deepcopy(status_data)
    data["temperatures"] = temperatures
    data["high_alarm_statuses"] = {sensor: dict(UNSET) for sensor in data["high_alarm_statuses"]}
    data["high_alarm_statuses"]["virtual_core"] = alarm
    return data


def numbers(value):
    if isinstance(value, dict):
        for item in value.values():
            yield from numbers(item)
    elif isinstance(value, list):
        for item in value:
            yield from numbers(item)
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        yield value


async def run_alarm_check(monkeypatch, tmp_path, client, phases, answer=""):
    """Run the check, changing the probe as each prompt is answered.

    A phase is the probe's payload, or the payload and the answer to give.
    """
    remaining = iter(phases)

    def ask(prompt):
        if prompt.startswith("Probe to use"):
            return "1"
        data = next(remaining)
        client.data, reply = data if isinstance(data, tuple) else (data, answer)
        return reply

    monkeypatch.setattr(live_check, "ask", ask)
    report = live_check.Report(tmp_path / "alarms-check.json", live_check.Secrets())
    await live_check.check_alarms(client, report, 0.05)
    return report, json.loads(report.path.read_text())


async def test_alarm_check_follows_an_alarm(monkeypatch, tmp_path, status_data):
    cold, warm = [20.5 + i for i in range(8)], [30.5 + i for i in range(8)]
    phases = [
        phase(status_data, core_alarm(True, False, False), cold),
        phase(status_data, core_alarm(True, True, True), warm),
        phase(status_data, core_alarm(True, True, False), warm),
        phase(status_data, core_alarm(False, False, False), cold),
    ]
    client = FakeClient(phases[0])
    report, saved = await run_alarm_check(monkeypatch, tmp_path, client, phases)

    results = {check["name"]: check["result"] for check in saved["checks"]}
    assert set(results.values()) == {"pass"}, results
    assert len(results) == 11
    sounding = live_check.latest(saved["alarm_phases"]["sounding"][0], "live")
    core = sounding["alarms"]["high_alarm_statuses"]["others"]["virtual_core"]
    assert core == {**core_alarm(True, True, True), "reading": "above"}
    assert sounding["alarms"]["high_alarm_statuses"]["unset"] == 10
    assert sounding["reported_as"] == "high virtual_core: set+tripped+alarming"
    off = live_check.latest(saved["alarm_phases"]["off"][0], "stored")
    assert off["reported_as"] == "high virtual_core: not set"
    assert not set(numbers(saved)) & set(cold + warm), "Readings must stay out of the report"


@pytest.mark.parametrize("retry", [True, False])
async def test_alarm_left_set_can_be_captured_again(monkeypatch, tmp_path, status_data, retry):
    cold, warm = [20.5 + i for i in range(8)], [30.5 + i for i in range(8)]
    silenced = phase(status_data, core_alarm(True, False, False), cold)
    off = phase(status_data, core_alarm(False, False, False), cold)
    phases = [
        phase(status_data, core_alarm(True, False, False), cold),
        phase(status_data, core_alarm(True, True, True), warm),
        phase(status_data, core_alarm(True, True, False), warm),
        silenced,  # Silenced, as in step 3, rather than turned off.
        (off, "r") if retry else (silenced, ""),
    ]
    client = FakeClient(phases[0])
    _, saved = await run_alarm_check(monkeypatch, tmp_path, client, phases)

    results = {check["name"]: check["result"] for check in saved["checks"]}
    expected = "pass" if retry else "FAIL"
    assert results["An alarm turned off is not reported as set (live)"] == expected
    assert results["An alarm turned off is not reported as set (stored)"] == expected
    assert len(saved["alarm_phases"]["off"]) == (2 if retry else 1)


async def test_skipped_alarm_steps_are_inconclusive(monkeypatch, tmp_path, status_data):
    client = FakeClient(status_data)
    _, saved = await run_alarm_check(monkeypatch, tmp_path, client, [status_data] * 4, answer="s")
    assert {check["result"] for check in saved["checks"]} == {"inconclusive"}
    assert saved["alarm_phases"] == {}


@pytest.mark.parametrize("entry", [None, [], "set"])
@pytest.mark.parametrize("alarm_key", live_check.ALARM_KEYS)
async def test_alarm_check_reports_unreadable_entries(
    monkeypatch, tmp_path, status_data, alarm_key, entry
):
    status_data["high_alarm_statuses"]["virtual_core"] = dict(UNSET)
    status_data[alarm_key]["virtual_core"] = entry
    client = FakeClient(status_data)
    _, saved = await run_alarm_check(monkeypatch, tmp_path, client, [status_data] * 4)

    check = next(
        check
        for check in saved["checks"]
        if check["name"] == "The library reads every reported alarm"
    )
    assert check["result"] == "FAIL"
    assert check["unreadable"] == [f"{alarm_key} virtual_core"]
    for source in ("live", "stored"):
        observation = live_check.latest(saved["alarm_phases"]["set"][0], source)
        assert observation["alarms"][alarm_key]["others"]["virtual_core"] == entry
        assert f"{alarm_key.split('_')[0]} virtual_core: unreadable" in observation["reported_as"]


@pytest.mark.parametrize(
    "reading,alarm,expected",
    [(30, 24, "above"), (20, 24, "below"), (24, 24, "equal"), (None, 24, "unknown")]
    + [(30, value, "unknown") for value in (None, True, "24")],
)
def test_compare_readings(reading, alarm, expected):
    assert live_check.compare(reading, alarm) == expected
