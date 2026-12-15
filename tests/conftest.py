"""Synthetic protocol data and a local service; never access real accounts."""

import asyncio
from copy import deepcopy
from datetime import UTC, datetime

import pytest
from aiohttp import web

import combustion_cloud.auth as auth_module
import combustion_cloud.client as client_module

SERIAL = "C0FFEE01"
UID = "synthetic-account"
ACCESS = "synthetic-secret-access"
REFRESH = "synthetic-secret-refresh"


@pytest.fixture
def status_data():
    stamp = datetime.now(UTC).isoformat()
    return {
        "device_serial_number": SERIAL,
        "device_type": "PROBE",
        "owner_id": UID,
        "timestamp": stamp,
        "collected_timestamp": stamp,
        "firmware_version": "v2.4.0",
        "hardware_revision": "v1.1-A1",
        "session_id": 123,
        "sample_period": 5000,
        "temperatures": [21.0 + i for i in range(8)],
        "virtual_sensors": {"virtual_core": "T1", "virtual_surface": "T4", "virtual_ambient": "T8"},
        "prediction_state": "PROBE_INSERTED",
        "prediction_mode": "TIME_TO_REMOVAL",
        "prediction_type": "NONE",
        "raw_prediction_seconds": 131071,
        "set_point_temperature": 60,
        "heat_start_temperature": 20,
        "estimated_core_c": 21.5,
        "battery_status": "OK",
        "food_safe_data": {
            "mode": "INTEGRATED",
            "product_type": "POULTRY",
            "serving": "IMMEDIATELY",
            "completion_criteria": {
                "select_thresh_ref_temp": 73.9,
                "z_value": 5.5,
                "ref_temp": 70,
                "dvalue_at_rt": 0.5,
                "target_log_reduction": 7,
            },
            "future_program_field": "kept",
        },
        "food_safe_status": {
            "state": "NOT_SAFE",
            "log_reduction": 0,
            "seconds_above_threshold": 0,
            "sequence_number": 42,
        },
        "high_alarm_statuses": alarms(virtual_core=54.4),
        "low_alarm_statuses": alarms(),
        "future_field": {"samples": [1, 2]},
    }


ALARM_SENSORS = (
    *(f"t{number}" for number in range(1, 9)),
    "virtual_core",
    "virtual_surface",
    "virtual_ambient",
)


def alarms(**set_temperatures):
    """Alarm statuses for every probe sensor, as the cloud reports them; unset ones read 0."""
    return {
        sensor: {
            "set": sensor in set_temperatures,
            "tripped": False,
            "alarming": False,
            "temperature": set_temperatures.get(sensor, 0),
        }
        for sensor in ALARM_SENSORS
    }


class Service:
    def __init__(self, status):
        self.status = status
        self.calls = []
        self.refreshes = 0
        self.reject_access = False
        self.reject_all = False
        self.auth_status = 200
        self.auth_error = None
        self.associations = [{"serial_number": SERIAL, "type": "PROBE"}]
        self.device_statuses = {}
        self.ws_gate = None
        self.api_status = 200
        self.refresh_statuses = []
        self.ws_statuses = []
        self.ws_behaviors = []
        self.sockets = []
        self.key = None
        self.response_override = None

    def credentials(self, refresh):
        n = self.refreshes
        if refresh:
            return {
                "user_id": UID,
                "id_token": f"{ACCESS}-{n}",
                "refresh_token": f"{REFRESH}-{n}",
                "expires_in": "3600",
            }
        return {
            "localId": UID,
            "idToken": f"{ACCESS}-{n}",
            "refreshToken": f"{REFRESH}-{n}",
            "expiresIn": "3600",
        }

    async def handle(self, request):
        self.calls.append(
            (request.method, request.path, dict(request.query), dict(request.headers))
        )
        if request.path.startswith("/identity/"):
            body = await request.json()
            assert body == {
                "email": "someone@example.test",
                "password": "test-secret",
                "returnSecureToken": True,
            }
            self.key = request.query["key"]
            return web.json_response(
                self.auth_error or self.credentials(False), status=self.auth_status
            )
        if request.path == "/token":
            body = await request.post()
            assert body["grant_type"] == "refresh_token"
            assert body["refresh_token"].startswith(REFRESH)
            await asyncio.sleep(0.01)  # Make concurrent-refresh races observable.
            self.refreshes += 1
            code = self.refresh_statuses.pop(0) if self.refresh_statuses else 200
            body = self.credentials(True) if code == 200 else self.auth_error or {}
            return web.json_response(body, status=code)
        if request.path == "/ws":
            if self.ws_statuses:
                code = self.ws_statuses.pop(0)
                if code != 200:
                    return web.json_response(
                        {"message": str(request.url)}, status=code, headers={"Retry-After": "2"}
                    )
            assert request.query["token"] == f"{ACCESS}-{self.refreshes}"
            if self.ws_gate is not None:
                await self.ws_gate.wait()
            socket = web.WebSocketResponse()
            await socket.prepare(request)
            self.sockets.append(socket)
            behavior = self.ws_behaviors.pop(0) if self.ws_behaviors else "status"
            if behavior == "close":
                await socket.close()
                return socket
            if isinstance(behavior, list):
                for frame in behavior:
                    await socket.send_json(frame)
                behavior = "status"
            if behavior == "invalid":
                await socket.send_str("not-json")
                behavior = "status"
            if behavior == "binary":
                await socket.send_bytes(b"unsupported")
                behavior = "status"
            if behavior == "unknown":
                await socket.send_json({"type": "future_update", "data": {"future": 1}})
            else:
                await socket.send_json(
                    {
                        "type": "probe_status_update",
                        "timestamp": self.status["timestamp"],
                        "data": self.status,
                        "connectionId": "synthetic-connection",
                    }
                )
            async for _ in socket:
                pass
            return socket
        assert request.method == "GET", "The package must not mutate cloud device state"
        bearer = request.headers.get("Authorization")
        if self.reject_all or (self.reject_access and bearer == f"Bearer {ACCESS}-0"):
            return web.json_response({"message": bearer}, status=401)
        assert bearer == f"Bearer {ACCESS}-{self.refreshes}"
        if self.response_override is not None:
            return web.Response(body=self.response_override)
        if self.api_status != 200:
            return web.json_response(
                {"message": bearer}, status=self.api_status, headers={"Retry-After": "12"}
            )
        if request.path.endswith(f"/user_preferences/{UID}"):
            return web.json_response(
                {
                    "uid": UID,
                    "associations": self.associations,
                    "unassociations": [{"serial_number": "REMOVED", "type": "PROBE"}],
                }
            )
        if request.path.endswith("/status"):
            override = self.device_statuses.get(request.path.split("/")[-2])
            if isinstance(override, int):
                return web.json_response({"message": bearer}, status=override)
            return web.json_response(override or deepcopy(self.status))
        if request.path.endswith("/preferences"):
            return web.json_response(
                {"serial_number": SERIAL, "preferences": {"name": "Synthetic probe"}}
            )
        if request.path.endswith("/sessions"):
            return web.json_response(
                {
                    "page": int(request.query["page"]),
                    "total_pages": 3,
                    "sessions": [{"device_type": 1, "name": "Synthetic cook"}],
                }
            )
        raise web.HTTPNotFound()


@pytest.fixture
async def service(monkeypatch, status_data):
    service = Service(status_data)
    app = web.Application()
    app.router.add_route("*", "/{path:.*}", service.handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    root = f"http://127.0.0.1:{port}"
    monkeypatch.setattr(auth_module, "IDENTITY_URL", root + "/identity/")
    monkeypatch.setattr(auth_module, "REFRESH_URL", root + "/token")
    monkeypatch.setattr(client_module, "API_URL", root + "/api")
    monkeypatch.setattr(client_module, "WS_URL", root.replace("http:", "ws:") + "/ws")
    try:
        yield service
    finally:
        for socket in service.sockets:
            await socket.close()
        await runner.cleanup()
