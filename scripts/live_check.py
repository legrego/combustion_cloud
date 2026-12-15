"""Check SafeCook-off and alarm reporting and token callback failures against a real account.

Prompts locally for credentials and writes a redacted report. The report never contains the
email, password, tokens, account ID, serial numbers or temperature readings. Values are included
only for SafeCook and alarm fields and a short list of other fields; everything else is reduced to
its type. Alarm observations say whether each reading was above or below its alarm, not what it
was.

    .venv/bin/python scripts/live_check.py
    .venv/bin/python scripts/live_check.py --only alarms

Nothing is changed through the cloud. SafeCook and alarm changes are made by hand in the
Combustion app, so use a probe that isn't in a real cook.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import logging
import os
import re
import signal
import sys
import traceback
import warnings
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from contextlib import aclosing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import combustion_cloud
from combustion_cloud import (
    AuthenticationError,
    AuthTokens,
    CloudEvent,
    CombustionCloudClient,
    CombustionCloudError,
    Connected,
    DeviceIdentity,
    DeviceStatus,
    Disconnected,
    ProductType,
)
from combustion_cloud.frozen import thaw

ROOT = Path(__file__).resolve().parent.parent
OUTPUT_DIRECTORY = ROOT / "check-results"
CALLBACK_MESSAGE = "Error in token update callback"
ROTATION_LEAD = 65  # Sockets rotate 30s before expiry; tokens under 60s refresh up front.
SAFECOOK_KEY = re.compile(r"safe|program", re.IGNORECASE)
SAFE_FIELDS = (
    "battery_status",
    "device_type",
    "firmware_version",
    "hardware_revision",
    "prediction_mode",
    "prediction_state",
    "prediction_type",
    "raw_prediction_seconds",
    "sample_period",
    "set_point_temperature",
)


class Secrets:
    """Private values seen during the run, replaced everywhere in the report."""

    def __init__(self) -> None:
        self._values: dict[str, str] = {}
        self._numbers: dict[int, str] = {}

    def add(self, value: str, label: str) -> None:
        if value:
            self._values.setdefault(value.casefold(), label)

    def add_tokens(self, tokens: AuthTokens) -> None:
        self.add(tokens.uid, "<uid>")
        self.add(tokens.id_token, "<id-token>")
        self.add(tokens.refresh_token, "<refresh-token>")

    def add_device(self, identity: DeviceIdentity, label: str) -> None:
        self.add(identity.serial_number, label)
        if identity.probe_serial is not None:
            self._numbers[identity.probe_serial] = label

    def found_in(self, text: str) -> list[str]:
        """Labels, never values, of the secrets present in some text."""
        folded = text.casefold()
        return sorted({label for value, label in self._values.items() if value in folded})

    def scrub(self, value: Any) -> Any:
        if isinstance(value, Mapping):
            return {str(self.scrub(str(key))): self.scrub(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.scrub(item) for item in value]
        if isinstance(value, str):
            # One pass, longest first, so that replacements are never themselves replaced.
            ordered = sorted(self._values, key=len, reverse=True)
            if not ordered:
                return value
            pattern = re.compile("|".join(re.escape(item) for item in ordered), re.IGNORECASE)
            return pattern.sub(
                lambda match: self._values.get(match[0].casefold(), "<redacted>"), value
            )
        if isinstance(value, int) and not isinstance(value, bool):
            return self._numbers.get(value, value)
        return value


class Report:
    """Accumulated results, rewritten after every step so that a partial run is usable."""

    def __init__(self, path: Path, secrets: Secrets) -> None:
        self.path = path
        self.secrets = secrets
        self.data: dict[str, Any] = {
            "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "python": sys.version.split()[0],
            "finished": False,
            "errors": [],
            "checks": [],
        }

    def check(self, name: str, passed: bool | None, **detail: Any) -> None:
        """Record a result. ``None`` means that the run could not settle it."""
        result = {True: "pass", False: "FAIL", None: "inconclusive"}[passed]
        self.data["checks"].append({"name": name, "result": result, **detail})
        print(f"  [{result}] {name}")
        self.save()

    def error(self, step: str, error: BaseException) -> None:
        entry = {"step": step, "type": type(error).__name__}
        if isinstance(error, CombustionCloudError):
            entry["message"] = str(error)  # Documented to hold no URLs, tokens or bodies.
        elif frames := traceback.extract_tb(error.__traceback__):
            entry["at"] = f"{Path(frames[-1].filename).name}:{frames[-1].lineno}"
        self.data["errors"].append(entry)
        print(f"  [error] {step}: {entry['type']} {entry.get('message', '')}")
        self.save()

    def save(self) -> None:
        text = json.dumps(self.secrets.scrub(self.data), indent=2, ensure_ascii=False) + "\n"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            file.write(text)


class LogCapture(logging.Handler):
    """Keep the library's logs in memory, and off the terminal."""

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def callback_errors(self) -> list[logging.LogRecord]:
        return [item for item in self.records if item.getMessage().startswith(CALLBACK_MESSAGE)]

    def summary(self) -> list[dict[str, Any]]:
        counts = Counter(
            (
                record.levelname,
                record.getMessage().partition("\n")[0],  # Tracebacks hold local paths.
                record.exc_info[0].__name__ if record.exc_info and record.exc_info[0] else None,
            )
            for record in self.records
        )
        return [
            {"level": level, "message": message, "exception": exception, "count": count}
            for (level, message, exception), count in counts.items()
        ]


def ask(prompt: str) -> str:
    """Prompt with no stream open. Ctrl-C stops at once, rather than on the next line."""
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        return input(prompt).strip()
    finally:
        signal.signal(signal.SIGINT, previous)


def ask_hidden(prompt: str) -> str:
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        with warnings.catch_warnings():
            # Refuse to fall back to a prompt that echoes.
            warnings.simplefilter("error", getpass.GetPassWarning)
            return getpass.getpass(prompt)
    finally:
        signal.signal(signal.SIGINT, previous)


async def sign_in(client: CombustionCloudClient, secrets: Secrets) -> AuthTokens:
    for attempt in range(3):
        email = ask_hidden("Combustion account email (hidden): ").strip()
        password = ask_hidden("Password (hidden): ")
        secrets.add(email, "<email>")
        secrets.add(password, "<password>")
        try:
            tokens = await client.login(email, password)
        except (AuthenticationError, ValueError) as error:
            if attempt == 2:
                raise
            print(f"Not signed in: {error}. Try again.")
            continue
        secrets.add_tokens(tokens)
        return tokens
    raise AssertionError("Unreachable")


# --- Token callback


class BrokenCallback:
    """Fails like a consumer whose storage is unavailable, unless ``failing`` is false.

    Either way, the tokens it receives are redacted from the report.
    """

    def __init__(self, secrets: Secrets, *, failing: bool = True) -> None:
        self.calls = 0
        self._secrets = secrets
        self._failing = failing

    def __call__(self, tokens: AuthTokens) -> None:
        self.calls += 1
        self._secrets.add_tokens(tokens)
        if not self._failing:
            return
        # Quote the token, as a storage error could, to check that it isn't logged.
        raise RuntimeError(f"Deliberate token callback failure: {tokens.refresh_token}")


async def check_callback(
    client: CombustionCloudClient,
    callback: BrokenCallback,
    original: AuthTokens,
    logs: LogCapture,
    report: Report,
) -> None:
    report.check(
        "Sign-in succeeds although on_token_update raises",
        callback.calls == 1 and client.tokens is original,
        callback_calls=callback.calls,
    )
    await client.get_account()
    report.check("Account is readable after the failed save", True)

    renewed = await client.refresh()
    report.check(
        "Refresh succeeds although on_token_update raises",
        callback.calls == 2 and client.tokens is renewed,
        callback_calls=callback.calls,
    )
    await client.get_account()
    report.check("Account is readable after the failed save of renewed tokens", True)

    # What a consumer is left with after a failed save: the token issued at sign-in.
    async with CombustionCloudClient() as restarted:
        try:
            resumed = await restarted.resume(original.refresh_token)
            report.secrets.add_tokens(resumed)
            await restarted.get_account()
            usable = True
        except AuthenticationError:
            usable = False
    report.check(
        "Refresh token from before the failed save still works after a restart",
        usable,
        service_rotated_refresh_token=renewed.refresh_token != original.refresh_token,
    )

    await check_rotation(client, callback, report)

    records = logs.callback_errors()
    formatter = logging.Formatter()
    report.check(
        "Every callback failure is logged as an error naming its exception",
        len(records) == callback.calls
        and all(
            record.levelno == logging.ERROR and ": RuntimeError" in record.getMessage()
            for record in records
        ),
        callback_calls=callback.calls,
        logged=len(records),
    )
    leaks = report.secrets.found_in("\n".join(formatter.format(item) for item in logs.records))
    report.check("No library log contains a secret or serial number", not leaks, leaked=leaks)


async def check_rotation(
    client: CombustionCloudClient, callback: BrokenCallback, report: Report
) -> None:
    """Make the live stream renew its session early, and see whether it continues."""
    print(f"  Waiting up to {ROTATION_LEAD + 15}s for the live stream to renew its session...")
    tokens = client.tokens
    assert tokens is not None
    soon = datetime.now(UTC) + timedelta(seconds=ROTATION_LEAD)
    object.__setattr__(tokens, "expires_at", soon)
    before = callback.calls
    connections = 0
    interruptions: list[str] = []
    try:
        async with asyncio.timeout(ROTATION_LEAD + 15):
            async with aclosing(client.events()) as events:
                async for event in events:
                    if isinstance(event, Connected):
                        connections += 1
                    elif isinstance(event, Disconnected):
                        interruptions.append(event.reason)
                    if connections == 2:
                        break
    except TimeoutError:
        pass
    rotated = callback.calls - before
    report.check(
        "Live stream reconnects although saving its renewed session fails",
        connections == 2 and rotated == 1 and not interruptions
        if connections and not interruptions
        else None,
        connections=connections,
        callback_calls=rotated,
        interruptions=interruptions,
    )


# --- SafeCook


def shape(value: Any) -> Any:
    """Describe a payload's structure without its values."""
    if isinstance(value, Mapping):
        return {key: shape(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        kinds: list[Any] = []
        for item in value:
            if (kind := shape(item)) not in kinds:
                kinds.append(kind)
        return kinds
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    return "number" if isinstance(value, (int, float)) else "string"


def classify(raw: Mapping[str, Any]) -> str:
    """Name how the program is reported. The raw values in the report are authoritative."""
    if "food_safe_data" not in raw:
        return "absent"
    program = raw["food_safe_data"]
    if program is None:
        return "null"
    if not isinstance(program, Mapping):
        return "not an object"
    criteria = program.get("completion_criteria")
    zeros = isinstance(criteria, Mapping) and not any(criteria.values())
    if program.get("mode") == "SIMPLIFIED" and program.get("product_type") == "DEFAULT":
        # Over Bluetooth, off is an all-zero program: Simplified, Default, 0 parameters.
        if criteria is None or zeros:
            return "all-zero program"
    return "program"


def without_raw(model: Any) -> Any:
    if isinstance(model, dict):
        return {key: without_raw(item) for key, item in model.items() if key != "raw"}
    return model


def observe(status: DeviceStatus, source: str) -> dict[str, Any]:
    raw: dict[str, Any] = thaw(status.raw)
    now = datetime.now(UTC)
    age = (now - status.sampled_at).total_seconds() if status.sampled_at else None
    keys = {key for key in raw if SAFECOOK_KEY.search(key)} | {"food_safe_data", "food_safe_status"}
    return {
        "source": source,
        "sample_age_seconds": None if age is None else round(age, 1),
        "reported_as": classify(raw),
        "safecook": {key: raw.get(key, "<absent>") for key in sorted(keys)},
        "library_reads": {
            "food_safe_data": without_raw(thaw(status.food_safe_data)),
            "program_set": status.food_safe_data and status.food_safe_data.program_set,
            "food_safe_status": without_raw(thaw(status.food_safe_status)),
        },
        "other": {key: raw[key] for key in SAFE_FIELDS if key in raw},
        "shape": shape(raw),
    }


def fingerprint(observation: Mapping[str, Any]) -> str:
    """Identify a way of reporting SafeCook, ignoring progress counters."""
    safecook = observation["safecook"]
    progress = safecook["food_safe_status"]
    state = progress.get("state") if isinstance(progress, dict) else progress
    others = {key: value for key, value in safecook.items() if key != "food_safe_status"}
    return json.dumps([others, state], sort_keys=True)


def program_mode(observation: Mapping[str, Any]) -> str | None:
    program = observation["safecook"]["food_safe_data"]
    return program.get("mode") if isinstance(program, dict) else None


Observer = Callable[[DeviceStatus, str], dict[str, Any]]


async def capture(
    client: CombustionCloudClient,
    identity: DeviceIdentity,
    seconds: float,
    describe: Observer = observe,
    key: Callable[[Mapping[str, Any]], str] = fingerprint,
) -> dict[str, Any]:
    """Collect each distinct live report for one probe, then its stored status."""
    variants: dict[str, dict[str, Any]] = {}
    event_types: Counter[str] = Counter()
    interruptions: list[str] = []
    started = asyncio.get_running_loop().time()
    print(f"  Capturing for {seconds:.0f}s...")

    def add(status: DeviceStatus, source: str) -> None:
        observation = describe(status, source)
        offset = round(asyncio.get_running_loop().time() - started, 1)
        variant = variants.setdefault(
            f"{source} {key(observation)}",
            {"count": 0, "first_seen_seconds": offset, "first": observation},
        )
        variant["count"] += 1
        variant["last_seen_seconds"] = offset
        variant["last"] = observation

    try:
        async with asyncio.timeout(seconds):
            async with aclosing(client.events()) as events:
                async for event in events:
                    if isinstance(event, Disconnected):
                        interruptions.append(event.reason)
                    elif isinstance(event, CloudEvent):
                        event_types[event.type] += 1
                        if event.status is not None and event.status.identity == identity:
                            add(event.status, "live")
    except TimeoutError:
        pass
    result: dict[str, Any] = {
        "event_types": dict(event_types),
        "interruptions": interruptions,
        "stored_status_error": None,
    }
    try:
        add(await client.get_status(identity), "stored")
    except CombustionCloudError as error:
        result["stored_status_error"] = f"{type(error).__name__}: {error}"
    result["variants"] = list(variants.values())
    return result


def latest(phase: Mapping[str, Any], source: str) -> dict[str, Any] | None:
    found = [item for item in phase["variants"] if item["last"]["source"] == source]
    if not found:
        return None
    newest = max(found, key=lambda item: float(item["last_seen_seconds"]))
    observation: dict[str, Any] = newest["last"]
    return observation


async def choose_probe(
    client: CombustionCloudClient, report: Report, describe: Observer = observe
) -> DeviceIdentity | None:
    snapshot = await client.get_snapshot()
    probes: list[DeviceIdentity] = []
    devices: list[dict[str, Any]] = []
    for number, identity in enumerate(snapshot.account.devices, 1):
        label = f"<device-{number}>"
        report.secrets.add_device(identity, label)
        status = snapshot.statuses.get(identity)
        error = snapshot.errors.get(identity)
        fresh = status is not None and status.is_fresh()
        devices.append(
            {
                "device": label,
                "type": identity.product_type,
                "live": fresh,
                "error": None if error is None else type(error).__name__,
                "stored": None if status is None else describe(status, "stored"),
            }
        )
        if identity.product_type == ProductType.PROBE:
            probes.append(identity)
            state = "live" if fresh else "not live"
            print(f"  {len(probes)}. {identity.serial_number} ({state})")
    report.data["devices"] = devices
    report.save()
    if not probes:
        report.check("Account has a probe to capture", None)
        return None
    while True:
        answer = ask(f"Probe to use, not one in a real cook [1-{len(probes)}], or s to skip: ")
        if answer.lower() == "s":
            return None
        if answer.isdecimal() and 1 <= int(answer) <= len(probes):
            return probes[int(answer) - 1]


async def check_safecook(client: CombustionCloudClient, report: Report, seconds: float) -> None:
    print("Keep the Combustion app open near the probe so that it uploads readings.")
    identity = await choose_probe(client, report)
    if identity is None:
        return
    report.data["captured_device"] = identity.serial_number
    phases: dict[str, Any] = {}
    report.data["phases"] = phases

    async def run(name: str) -> dict[str, Any]:
        result = await capture(client, identity, seconds)
        phases.setdefault(name, []).append(result)
        report.save()
        for source in ("live", "stored"):
            seen = latest(result, source)
            print(f"  {source}: {seen['reported_as'] if seen else 'nothing received'}")
        return result

    print("\nStep 1 of 3: SafeCook ON. In the app, give this probe any SafeCook program.")
    ask("Press Enter once the app shows SafeCook on: ")
    on = await run("on")

    print("\nStep 2 of 3: SafeCook OFF. In the app, turn SafeCook off for this probe.")
    ask("Press Enter once the app shows SafeCook off: ")
    while True:
        off = await run("off")
        seen_on, seen_off = latest(on, "live"), latest(off, "live")
        if seen_on and seen_off and fingerprint(seen_on) != fingerprint(seen_off):
            break
        print("  No live change was seen between on and off.")
        if ask("Type r to capture off again, or press Enter to continue: ").lower() != "r":
            break

    print("\nStep 3 of 3 (optional): a SIMPLIFIED program, to confirm it doesn't look like off.")
    simplified = None
    while ask("Set one in the app and press Enter, or type s to skip: ").lower() != "s":
        simplified = await run("simplified")
        if (seen := latest(simplified, "live")) and program_mode(seen) == "SIMPLIFIED":
            break
        print("  The program received was not a Simplified one.")

    for source in ("live", "stored"):
        before, after = latest(on, source), latest(off, source)
        distinct = None
        if before and after:
            distinct = fingerprint(before) != fingerprint(after)
        report.check(
            f"SafeCook off is reported differently from on ({source})",
            distinct,
            on=before and before["reported_as"],
            off=after and after["reported_as"],
        )
        third = latest(simplified, source) if simplified else None
        if third and after:
            report.check(
                f"SafeCook off is reported differently from a Simplified program ({source})",
                fingerprint(third) != fingerprint(after)
                if program_mode(third) == "SIMPLIFIED"
                else None,
                mode=program_mode(third),
                simplified=third["reported_as"],
            )
        if after:
            report.check(
                f"SafeCook off looks like Bluetooth's all-zero program ({source})",
                after["reported_as"] == "all-zero program" if distinct else None,
                off=after["reported_as"],
            )
    print("\nRestore the probe's SafeCook setting in the app if you want it back.")


# --- Alarms

ALARM_KEYS = ("high_alarm_statuses", "low_alarm_statuses")
UNSET_ALARM = {"set": False, "tripped": False, "alarming": False, "temperature": 0}


def readings(status: DeviceStatus) -> dict[str, float | None]:
    """Each alarm sensor's reading, by the name the alarm payloads use."""
    found: dict[str, float | None] = {
        f"t{number}": value for number, value in enumerate(status.temperatures, 1)
    }
    for sensor in ("core", "surface", "ambient"):
        found[f"virtual_{sensor}"] = status.virtual_temperature(sensor)
    return found


def compare(reading: float | None, alarm: Any) -> str:
    if reading is None or isinstance(alarm, bool) or not isinstance(alarm, (int, float)):
        return "unknown"
    return "above" if reading > alarm else "below" if reading < alarm else "equal"


def observe_alarms(status: DeviceStatus, source: str) -> dict[str, Any]:
    """Alarms other than unset ones, with how each reading compared, but not the reading."""
    raw: dict[str, Any] = thaw(status.raw)
    now = datetime.now(UTC)
    age = (now - status.sampled_at).total_seconds() if status.sampled_at else None
    current = readings(status)
    reported: dict[str, Any] = {}
    parsed: dict[str, Any] = {}
    summary: list[str] = []
    for name, alarms in zip(ALARM_KEYS, (status.high_alarms, status.low_alarms), strict=True):
        payload = raw.get(name, "<absent>")
        if not isinstance(payload, dict):
            reported[name] = payload
            continue
        notable = {
            sensor: {**entry, "reading": compare(current.get(sensor), entry.get("temperature"))}
            if isinstance(entry, dict)
            else entry
            for sensor, entry in payload.items()
            if entry != UNSET_ALARM
        }
        reported[name] = {"unset": len(payload) - len(notable), "others": notable}
        parsed[name] = {
            "read": len(alarms),
            "unreadable": sorted(set(payload) - set(alarms)),
            "others": {
                sensor: without_raw(thaw(alarm))
                for sensor, alarm in alarms.items()
                if sensor in notable
            },
        }
        for sensor, entry in notable.items():
            if not isinstance(entry, dict):
                summary.append(f"{name.split('_')[0]} {sensor}: unreadable")
                continue
            flags = [flag for flag in ("set", "tripped", "alarming") if entry.get(flag) is True]
            summary.append(f"{name.split('_')[0]} {sensor}: {'+'.join(flags) or 'not set'}")
    return {
        "source": source,
        "sample_age_seconds": None if age is None else round(age, 1),
        "reported_as": "; ".join(summary) or "no alarms set",
        "alarms": reported,
        "library_reads": parsed,
        "other": {key: raw[key] for key in SAFE_FIELDS if key in raw},
        "shape": shape(raw),
    }


def alarm_fingerprint(observation: Mapping[str, Any]) -> str:
    return json.dumps(observation["alarms"], sort_keys=True)


def alarm_flag(observation: Mapping[str, Any] | None, flag: str) -> bool | None:
    """Whether any reported high alarm has a flag set; ``None`` without an observation."""
    if observation is None:
        return None
    high = observation["alarms"].get("high_alarm_statuses")
    if not isinstance(high, dict):
        return None
    return any(
        isinstance(entry, dict) and entry.get(flag) is True for entry in high["others"].values()
    )


async def check_alarms(client: CombustionCloudClient, report: Report, seconds: float) -> None:
    print("Keep the Combustion app open near the probe, and the probe out of its charger.")
    identity = await choose_probe(client, report, observe_alarms)
    if identity is None:
        return
    report.data["captured_device"] = identity.serial_number
    phases: dict[str, Any] = {}
    report.data["alarm_phases"] = phases

    async def run(name: str) -> dict[str, Any]:
        result = await capture(client, identity, seconds, observe_alarms, alarm_fingerprint)
        phases.setdefault(name, []).append(result)
        report.save()
        for source in ("live", "stored"):
            seen = latest(result, source)
            print(f"  {source}: {seen['reported_as'] if seen else 'nothing received'}")
        return result

    steps = (
        (
            "set",
            "Step 1 of 4: SET. In the app, set a HIGH alarm on this probe's core, 3-5 degrees\n"
            "above its current core reading. Leave the probe at room temperature.",
            "Press Enter once the app shows the alarm set: ",
        ),
        (
            "sounding",
            "Step 2 of 4: SOUNDING. Warm the probe's tip in your closed hand, or in a mug of warm\n"
            "tap water, until the app sounds the alarm. Don't silence it, and keep it warm.",
            "Press Enter once the alarm sounds: ",
        ),
        (
            "silenced",
            "Step 3 of 4: SILENCED. Silence the alarm in the app, and keep the probe warm.",
            "Press Enter once it is silenced: ",
        ),
        (
            "off",
            "Step 4 of 4: OFF. Put the probe down, then turn the high alarm itself off in the\n"
            "app. Silencing isn't enough: the app should no longer show the alarm's bell.",
            "Press Enter once the app shows no alarm: ",
        ),
    )
    results: dict[str, dict[str, Any]] = {}
    for name, instructions, prompt in steps:
        print(f"\n{instructions}")
        if ask(prompt + "(or type s to skip) ").lower() == "s":
            continue
        results[name] = await run(name)
        # Silencing is easily taken for turning off, which would leave nothing to report.
        while name == "off" and alarm_flag(latest(results[name], "live"), "set"):
            print("  The alarm is still reported as set.")
            if ask("Turn it off and type r to capture again, or press Enter: ").lower() != "r":
                break
            results[name] = await run(name)

    expectations = (
        ("set", "set", True, "An alarm set in the app is reported as set"),
        ("sounding", "alarming", True, "A sounding alarm is reported as alarming"),
        ("sounding", "tripped", True, "A sounding alarm is reported as tripped"),
        ("silenced", "alarming", False, "A silenced alarm is not reported as alarming"),
        ("off", "set", False, "An alarm turned off is not reported as set"),
    )
    for phase, flag, expected, name in expectations:
        for source in ("live", "stored"):
            seen = latest(results[phase], source) if phase in results else None
            value = alarm_flag(seen, flag)
            report.check(
                f"{name} ({source})",
                None if value is None else value == expected,
                reported_as=seen and seen["reported_as"],
            )
    unreadable = sorted(
        {
            f"{name} {sensor}"
            for result in results.values()
            for variant in result["variants"]
            for observation in (variant["first"], variant["last"])
            for name, parsed in observation["library_reads"].items()
            for sensor in parsed["unreadable"]
        }
    )
    report.check(
        "The library reads every reported alarm",
        not unreadable if results else None,
        unreadable=unreadable,
    )
    print("\nRestore the probe's alarms in the app if you want them back.")


# --- Entry point


async def step(report: Report, name: str, action: Callable[[], Awaitable[None]]) -> None:
    """Keep later steps and the report when one step fails."""
    print(f"\n{name}")
    try:
        await action()
    except Exception as error:
        report.error(name, error)


async def run_checks(args: argparse.Namespace, report: Report, logs: LogCapture) -> None:
    # Only the callback check needs saving to fail; elsewhere it would just add errors to the log.
    callback = BrokenCallback(report.secrets, failing=args.only in (None, "callback"))
    async with CombustionCloudClient(on_token_update=callback) as client:
        original = await sign_in(client, report.secrets)
        if args.only in (None, "callback"):
            # Register serial numbers first, so that the log check covers them.
            for number, identity in enumerate((await client.get_account()).devices, 1):
                report.secrets.add_device(identity, f"<device-{number}>")
            await step(
                report,
                "Token callback",
                lambda: check_callback(client, callback, original, logs, report),
            )
        if args.only in (None, "safecook"):
            await step(report, "SafeCook", lambda: check_safecook(client, report, args.seconds))
        if args.only in (None, "alarms"):
            await step(report, "Alarms", lambda: check_alarms(client, report, args.seconds))


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--only", choices=("callback", "safecook", "alarms"), help="run one set of checks"
    )
    parser.add_argument("--seconds", type=float, default=45, help="length of each capture")
    parser.add_argument(
        "--output",
        type=Path,
        help="report path; by default check-results/live-check.json, or <check>-check.json",
    )
    args = parser.parse_args()
    if args.output is None:
        # Separate files, so that checking one thing keeps earlier reports of the others.
        args.output = OUTPUT_DIRECTORY / f"{args.only or 'live'}-check.json"
    if not sys.stdin.isatty():
        parser.error("run this in a terminal, so that credentials can be entered privately")
    if not Path(combustion_cloud.__file__).resolve().is_relative_to(ROOT / "src"):
        parser.error("combustion_cloud is not this checkout; run pip install -e . first")

    logs = LogCapture()
    logger = logging.getLogger("combustion_cloud")
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    logger.addHandler(logs)

    report = Report(args.output, Secrets())
    try:
        asyncio.run(run_checks(args, report, logs))
        report.data["finished"] = True
    except (KeyboardInterrupt, EOFError):
        print("\nStopped early; saving what was captured.")
    except Exception as error:
        report.error("Sign-in", error)
    finally:
        report.data["logs"] = logs.summary()
        report.save()
        print(f"\nRedacted report: {args.output}")
    return 0 if report.data["finished"] and not report.data["errors"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
