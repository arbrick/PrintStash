"""The mock Snapmaker U1 that the U1 provider is tested against.

The provider's fail-closed send sequence is only as proven as this emulator: a
fault that does not fire, or a map guard that lets a write through, would turn a
provider test green without exercising anything. Run over a real socket because
two faults are about the connection itself.
"""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from websockets.sync.client import connect

from printstash_core_testkit import start_server
from printstash_core_testkit.mock_printer import create_app, main

GOLDEN_DIR = Path(__file__).parents[4] / "tests" / "testdata" / "contract-out"
IDENTITY = [0, 1, 2, 3]
FILENAME = "part.gcode"
FAULT_DEFAULTS = {
    "reject_map": False,
    "ignore_map": False,
    "fail_map_after_n": None,
    "reject_upload": False,
    "stall_upload": False,
    "reject_start": False,
    "start_500": False,
    "drop_start_response": False,
    "start_lag": None,
    "busy_after_upload": False,
    "busy_after_map": False,
    "busy_start_400": False,
    "other_client_at_start": False,
    "busy_at_start": False,
    "empty_slot_after_upload": None,
    "fail_verify_query": False,
    "keep_map_after_print": False,
}


class U1:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url
        self.http = httpx.Client(base_url=base_url, timeout=5)

    def state(self) -> dict:
        return self.http.get("/__mock/state").json()

    def patch(self, **body: object) -> httpx.Response:
        return self.http.post("/__mock/state", json=body)

    def fault(self, **faults: object) -> None:
        self.patch(faults=faults).raise_for_status()

    def log(self) -> list[dict]:
        return self.http.get("/__mock/gcode-log").json()["entries"]

    def status(self, query: str = "") -> dict:
        response = self.http.get(f"/printer/objects/query?{query}")
        return response.json()["result"]["status"]

    def gcode(self, script: str) -> httpx.Response:
        return self.http.post("/printer/gcode/script", params={"script": script})

    def map(self, config: int, mapped: int) -> httpx.Response:
        return self.gcode(
            f"SET_PRINT_EXTRUDER_MAP CONFIG_EXTRUDER={config} MAP_EXTRUDER={mapped}"
        )

    def upload(self, name: str = FILENAME, print_now: bool = False) -> httpx.Response:
        return self.http.post(
            "/server/files/upload",
            data={"root": "gcodes", "print": "true" if print_now else "false"},
            files={"file": (name, b"G28\n")},
        )

    def start(self, name: str = FILENAME) -> httpx.Response:
        return self.http.post("/printer/print/start", params={"filename": name})

    def wait_for_state(self, expected: str) -> None:
        deadline = time.monotonic() + 5
        while self.state()["print_state"] != expected:
            assert time.monotonic() < deadline, self.state()
            time.sleep(0.05)


def _serve(**kwargs: object) -> Iterator[U1]:
    app, _ = create_app(profile="snapmaker_u1", **kwargs)
    server = start_server(app)
    client = U1(server.base_url)
    try:
        yield client
    finally:
        client.http.post("/__mock/reset")
        client.http.close()
        server.stop()


@pytest.fixture
def u1() -> Iterator[U1]:
    yield from _serve(print_seconds=60)


@pytest.fixture
def quick_u1() -> Iterator[U1]:
    yield from _serve(print_seconds=0.3)


def _golden(label: str, body: dict) -> None:
    GOLDEN_DIR.mkdir(parents=True, exist_ok=True)
    path = GOLDEN_DIR / f"mock-u1-state.v1.{label}.json"
    path.write_text(json.dumps(body, indent=2) + "\n")


class TestStatus:
    def test_reports_four_extruders(self, u1: U1) -> None:
        status = u1.status("extruder&extruder1&extruder2&extruder3")

        assert [status[name]["state"] for name in status] == [
            "ACTIVATE",
            "PARKED",
            "PARKED",
            "PARKED",
        ]

    def test_reports_the_print_task_config(self, u1: U1) -> None:
        status = u1.status("print_task_config")

        assert status["print_task_config"] == {
            "filament_type": ["PLA", "PLA", "PLA", "PETG"],
            "filament_vendor": ["Snapmaker", "Snapmaker", "Snapmaker", "Generic"],
            "filament_color_rgba": ["F5F5F0FF", "1F2328FF", "C62D2DFF", "1C6FC6FF"],
            "filament_exist": [True, True, True, True],
            "extruder_map_table": [*IDENTITY, *([0] * 28)],
        }

    def test_reports_every_object_without_parameters(self, u1: U1) -> None:
        assert set(u1.status()) == {
            "webhooks",
            "print_stats",
            "virtual_sdcard",
            "display_status",
            "pause_resume",
            "heater_bed",
            "toolhead",
            "gcode_move",
            "fan",
            "idle_timeout",
            "extruder",
            "extruder1",
            "extruder2",
            "extruder3",
            "print_task_config",
            "led cavity_led",
        }

    def test_omits_unknown_objects(self, u1: U1) -> None:
        assert u1.status("mystery&fan") == {"fan": {"speed": 0.0}}

    def test_applies_the_recognised_gcode_lines(self, u1: U1) -> None:
        u1.gcode(
            "M220 S50\nM106 S255\nM140 S60\nM104 T2 S200\nSET_LED LED=x WHITE=1\nG28"
        ).raise_for_status()

        status = u1.status()

        assert (
            status["gcode_move"]["speed_factor"],
            status["fan"]["speed"],
            status["heater_bed"]["target"],
            status["extruder2"]["target"],
            status["led cavity_led"]["color_data"],
        ) == (0.5, 1.0, 60.0, 200.0, [[0, 0, 0, 1]])

    def test_requires_the_api_key(self) -> None:
        server = _serve(api_key="key")
        client = next(server)

        response = client.http.get("/server/info")

        assert response.json() == {"error": {"code": 401, "message": "Unauthorized"}}
        server.close()


class TestExtruderMap:
    def test_writes_one_entry(self, u1: U1) -> None:
        response = u1.map(0, 2)

        assert response.json() == {"result": "ok"}
        assert u1.state()["extruder_map_table"] == [2, 1, 2, 3]
        assert u1.log() == [
            {
                "seq": 1,
                "kind": "gcode",
                "script": "SET_PRINT_EXTRUDER_MAP CONFIG_EXTRUDER=0 MAP_EXTRUDER=2",
                "accepted": True,
            }
        ]
        _golden("remapped", u1.state())

    @pytest.mark.parametrize("print_state", ["printing", "paused"])
    def test_refuses_a_write_while_busy(self, u1: U1, print_state: str) -> None:
        u1.patch(print_state=print_state)

        response = u1.map(0, 2)

        assert response.status_code == 400
        assert response.json()["error"]["message"] == (
            "not allowed to set extruder map during printing!"
        )
        assert u1.state()["extruder_map_table"] == IDENTITY
        assert u1.log()[0]["accepted"] is False

    @pytest.mark.parametrize(
        "arguments",
        [
            "CONFIG_EXTRUDER=4 MAP_EXTRUDER=0",
            "CONFIG_EXTRUDER=0 MAP_EXTRUDER=-1",
            "CONFIG_EXTRUDER=a MAP_EXTRUDER=0",
            "CONFIG_EXTRUDER=0",
        ],
    )
    def test_rejects_an_invalid_index(self, u1: U1, arguments: str) -> None:
        response = u1.gcode(f"SET_PRINT_EXTRUDER_MAP {arguments}")

        assert response.json()["error"] == {
            "code": 400,
            "message": "invalid extruder index",
        }
        assert u1.state()["extruder_map_table"] == IDENTITY

    def test_aborts_the_script_at_the_first_failing_line(self, u1: U1) -> None:
        u1.gcode("G28\nSET_PRINT_EXTRUDER_MAP CONFIG_EXTRUDER=9\nM220 S50")

        assert [entry["accepted"] for entry in u1.log()] == [True, False]

    def test_fails_one_write_after_n(self, u1: U1) -> None:
        u1.fault(fail_map_after_n=1)

        codes = [u1.map(i, 3).status_code for i in range(3)]

        assert codes == [200, 400, 200]
        assert u1.state()["faults"]["fail_map_after_n"] is None
        assert [entry["accepted"] for entry in u1.log()] == [True, False, True]

    def test_rejects_every_write(self, u1: U1) -> None:
        u1.fault(reject_map=True)

        codes = [u1.map(i, 3).status_code for i in range(4)]

        assert codes == [400] * 4
        assert u1.state()["extruder_map_table"] == IDENTITY

    def test_ignores_writes_while_answering_ok(self, u1: U1) -> None:
        u1.fault(ignore_map=True)

        response = u1.map(0, 3)

        assert response.status_code == 200
        assert u1.state()["extruder_map_table"] == IDENTITY

    def test_goes_busy_after_the_last_entry(self, u1: U1) -> None:
        u1.fault(busy_after_map=True)

        codes = [u1.map(i, i).status_code for i in range(4)]

        assert codes == [200] * 4
        assert u1.state()["print_state"] == "printing"
        assert u1.state()["faults"]["busy_after_map"] is False

    def test_answers_the_verify_query_with_500_once(self, u1: U1) -> None:
        u1.fault(fail_verify_query=True)
        query = "/printer/objects/query?print_task_config=extruder_map_table"
        other = u1.http.get("/printer/objects/query?print_task_config")

        codes = [u1.http.get(query).status_code for _ in range(2)]

        assert other.status_code == 200
        assert codes == [500, 200]


class TestPrint:
    def test_starts_an_uploaded_file(self, u1: U1) -> None:
        u1.map(0, 2)
        u1.upload()

        response = u1.start()

        status = u1.status()
        assert response.json() == {"result": "ok"}
        assert status["print_stats"]["state"] == "printing"
        assert status["toolhead"]["extruder"] == "extruder2"
        assert status["extruder2"]["target"] == 220.0
        assert status["heater_bed"]["target"] == 65.0
        assert u1.state()["extruder_map_table"] == [2, 1, 2, 3]
        _golden("printing", {**u1.state(), "progress": 0})

    def test_answers_an_upload_like_moonraker(self, u1: U1) -> None:
        response = u1.upload()

        assert response.status_code == 201
        assert response.json() == {
            "item": {"path": FILENAME, "root": "gcodes"},
            "print_started": False,
            "action": "create_file",
        }

    def test_refuses_to_print_an_upload_while_busy(self, u1: U1) -> None:
        u1.patch(print_state="printing")

        response = u1.upload(print_now=True)

        assert response.status_code == 400
        assert u1.state()["files"] == []

    def test_refuses_a_second_start(self, u1: U1) -> None:
        u1.upload()
        u1.start()

        response = u1.start()

        assert response.status_code == 200
        assert response.json() == {
            "result": {
                "state": "error",
                "message": "Printer is not ready to start a new print job.",
            }
        }

    def test_refuses_a_second_start_with_a_400_on_request(self, u1: U1) -> None:
        u1.fault(busy_start_400=True)
        u1.upload()
        u1.start()

        response = u1.start()

        assert response.json()["error"]["message"] == "Printer is busy"

    def test_another_client_wins_the_race_and_the_start_is_refused(
        self, u1: U1
    ) -> None:
        u1.fault(busy_at_start=True)
        u1.upload()

        response = u1.start()

        assert response.json()["result"]["state"] == "error"
        assert u1.state()["filename"] == "other_client.gcode"
        assert u1.state()["faults"]["busy_at_start"] is False

    def test_another_client_starts_its_own_file_instead(self, u1: U1) -> None:
        u1.fault(other_client_at_start=True)
        u1.upload()

        response = u1.start()

        assert response.json() == {"result": "ok"}
        assert u1.state()["print_state"] == "printing"
        assert u1.state()["filename"] == "other_client.gcode"
        assert u1.state()["faults"]["other_client_at_start"] is False

    def test_refuses_an_unknown_file(self, u1: U1) -> None:
        response = u1.start("missing.gcode")

        assert response.json()["error"] == {"code": 404, "message": "File not found"}

    def test_resets_the_map_on_completion(self, quick_u1: U1) -> None:
        quick_u1.map(0, 2)
        quick_u1.upload()
        quick_u1.start()

        quick_u1.wait_for_state("complete")

        jobs = quick_u1.http.get("/server/history/list").json()["result"]["jobs"]
        assert quick_u1.state()["extruder_map_table"] == IDENTITY
        assert [job["status"] for job in jobs] == ["completed"]

    @pytest.mark.parametrize("action", ["print/cancel", "emergency_stop"])
    def test_resets_the_map_when_a_print_is_stopped(self, u1: U1, action: str) -> None:
        u1.map(0, 2)
        u1.upload()
        u1.start()

        u1.http.post(f"/printer/{action}")

        assert u1.state()["extruder_map_table"] == IDENTITY

    def test_records_a_cancelled_job(self, u1: U1) -> None:
        u1.upload()
        u1.start()

        u1.http.post("/printer/print/cancel")

        jobs = u1.http.get("/server/history/list").json()["result"]["jobs"]
        assert (jobs[0]["filename"], jobs[0]["status"]) == (FILENAME, "cancelled")

    @pytest.mark.parametrize("action", ["print/cancel", "emergency_stop"])
    def test_keeps_the_map_after_a_stop(self, u1: U1, action: str) -> None:
        u1.fault(keep_map_after_print=True)
        u1.map(0, 2)
        u1.upload()
        u1.start()

        u1.http.post(f"/printer/{action}")

        assert u1.state()["extruder_map_table"] == [2, 1, 2, 3]

    def test_keeps_the_map_after_completion(self, quick_u1: U1) -> None:
        quick_u1.fault(keep_map_after_print=True)
        quick_u1.map(0, 2)
        quick_u1.upload()
        quick_u1.start()

        quick_u1.wait_for_state("complete")

        assert quick_u1.state()["extruder_map_table"] == [2, 1, 2, 3]

    def test_refuses_a_start(self, u1: U1) -> None:
        u1.fault(reject_start=True)
        u1.upload()

        response = u1.start()

        assert response.json()["error"] == {"code": 400, "message": "start refused"}
        assert u1.state()["print_state"] == "standby"
        assert u1.state()["faults"]["reject_start"] is True
        assert u1.log()[-1]["status"] == 400

    def test_rejects_an_upload(self, u1: U1) -> None:
        u1.fault(reject_upload=True)

        response = u1.upload()

        assert response.status_code == 500
        assert u1.state()["faults"]["reject_upload"] is True

    def test_fails_one_start_with_500(self, u1: U1) -> None:
        u1.fault(start_500=True)
        u1.upload()

        response = u1.start()

        assert response.status_code == 500
        assert u1.state()["print_state"] == "standby"
        assert u1.state()["faults"]["start_500"] is False

    def test_goes_busy_after_an_upload(self, u1: U1) -> None:
        u1.fault(busy_after_upload=True)

        u1.upload()

        assert u1.state()["print_state"] == "printing"
        assert u1.state()["faults"]["busy_after_upload"] is False
        assert u1.map(0, 2).status_code == 400

    def test_empties_a_slot_after_an_upload(self, u1: U1) -> None:
        u1.fault(empty_slot_after_upload=2)

        u1.upload()

        config = u1.status("print_task_config")["print_task_config"]
        assert config["filament_exist"] == [True, True, False, True]
        assert u1.state()["faults"]["empty_slot_after_upload"] is None

    def test_starts_the_print_while_dropping_the_response(self, u1: U1) -> None:
        u1.fault(drop_start_response=True)
        u1.upload()

        with pytest.raises(httpx.TransportError):
            u1.start()

        assert u1.state()["print_state"] == "printing"
        assert u1.state()["faults"]["drop_start_response"] is False
        assert u1.log()[-1] == {
            "seq": 2,
            "kind": "request",
            "method": "POST",
            "path": "/printer/print/start",
            "query": {"filename": FILENAME},
            "status": None,
            "dropped": True,
        }
        assert u1.start().json()["result"]["state"] == "error"

    def test_reports_standby_during_the_start_lag(self, u1: U1) -> None:
        u1.fault(start_lag=1)
        u1.upload()
        began = time.monotonic()
        u1.start().raise_for_status()
        during = u1.state()

        u1.wait_for_state("printing")

        assert during["print_state"] == "standby"
        assert during["faults"]["start_lag"] is None
        assert time.monotonic() - began >= 1

    def test_accepts_commands_inside_the_start_lag(self, u1: U1) -> None:
        u1.fault(start_lag=30)
        u1.upload()
        u1.start()

        codes = [u1.map(0, 2).status_code, u1.start().status_code]

        assert codes == [200, 200]
        assert [entry.get("during_lag") for entry in u1.log()] == [
            None,
            None,
            True,
            True,
        ]

    def test_never_answers_a_stalled_upload(self, u1: U1) -> None:
        u1.fault(stall_upload=True)

        with pytest.raises(httpx.ReadTimeout):
            u1.upload()

        deleted = u1.http.delete(f"/server/files/gcodes/{FILENAME}")
        assert deleted.json() == {
            "result": {"item": {"path": FILENAME, "root": "gcodes"}}
        }
        assert u1.state()["files"] == []
        assert u1.state()["faults"]["stall_upload"] is False
        assert [(e["method"], e["status"]) for e in u1.log()] == [
            ("POST", None),
            ("DELETE", 200),
        ]


class TestCamera:
    def test_is_asleep_until_started(self, u1: U1) -> None:
        assert u1.http.get("/server/files/camera/monitor.jpg").status_code == 404

    def test_serves_a_frame_once_started(self, u1: U1) -> None:
        with connect(f"{u1.base_url.replace('http', 'ws')}/websocket") as ws:
            ws.send(
                json.dumps(
                    {"jsonrpc": "2.0", "method": "camera.start_monitor", "id": 7}
                )
            )
            reply = json.loads(ws.recv(timeout=5))

        frame = u1.http.get("/server/files/camera/monitor.jpg")

        assert reply == {"jsonrpc": "2.0", "result": {"state": "success"}, "id": 7}
        assert frame.headers["content-type"] == "image/jpeg"
        assert frame.content.startswith(b"\xff\xd8")

    def test_has_no_extended_firmware_snapshot(self, u1: U1) -> None:
        assert u1.http.get("/webcam/snapshot.jpg").status_code == 404


class TestControls:
    def test_has_no_spoolman(self, u1: U1) -> None:
        response = u1.http.get("/server/spoolman/spool_id")

        assert response.json() == {"error": {"code": 404, "message": "Not Found"}}

    def test_shows_the_forced_states(self, u1: U1) -> None:
        u1.patch(
            print_state="paused",
            webhooks_state="startup",
            idle_timeout_state="Printing",
        )

        status = u1.status()

        assert status["pause_resume"] == {"is_paused": True}
        assert status["webhooks"]["state"] == "startup"
        assert status["idle_timeout"] == {"state": "Printing"}

    def test_replaces_filament_slots(self, u1: U1) -> None:
        u1.patch(filament={"exist": [True, True, False, True]})

        config = u1.status("print_task_config")["print_task_config"]

        assert config["filament_exist"] == [True, True, False, True]

    @pytest.mark.parametrize(
        "body",
        [
            {"print_state": "melting"},
            {"webhooks_state": None},
            {"faults": {"unknown": True}},
            {"faults": {"reject_map": 1}},
            {"faults": {"empty_slot_after_upload": 4}},
            {"faults": {"fail_map_after_n": -1}},
            {"filament": {"exist": [True]}},
        ],
    )
    def test_rejects_an_invalid_patch(self, u1: U1, body: dict) -> None:
        response = u1.patch(**body)

        assert response.status_code == 422
        assert u1.state()["faults"] == FAULT_DEFAULTS

    def test_returns_to_the_initial_state_on_reset(self, u1: U1) -> None:
        initial = u1.state()
        u1.upload()
        u1.map(0, 2)
        u1.patch(
            print_state="printing",
            webhooks_state="error",
            idle_timeout_state="Idle",
            filament={"exist": [False] * 4},
            faults={
                key: {"fail_map_after_n": 1, "start_lag": 2.5}.get(
                    key, 1 if key == "empty_slot_after_upload" else True
                )
                for key in FAULT_DEFAULTS
            },
        ).raise_for_status()
        _golden("faulted", u1.state())

        response = u1.http.post("/__mock/reset")

        assert response.json() == {"ok": True}
        assert u1.state() == initial
        assert u1.log() == []
        assert u1.status("print_task_config=filament_exist") == {
            "print_task_config": {"filament_exist": [True] * 4}
        }
        _golden("initial", initial)


class TestGenericProfile:
    @pytest.mark.parametrize(
        ("method", "path", "body"),
        [
            (
                "GET",
                "/server/info",
                b'{"result":{"klippy_connected":true,"klippy_state":"ready"}}',
            ),
            ("POST", "/printer/print/start?filename=x", b'{"result":"ok"}'),
            ("GET", "/spoolman/api/v1/info", b'{"version":"mock-spoolman-1.0"}'),
            ("GET", "/__mock/state", b'{"detail":"Not Found"}'),
        ],
    )
    def test_answers_as_before(self, method: str, path: str, body: bytes) -> None:
        app, _ = create_app()
        server = start_server(app)

        try:
            response = httpx.request(method, server.base_url + path)
        finally:
            server.stop()

        assert response.content == body


class TestCreateApp:
    def test_rejects_an_unknown_profile(self) -> None:
        with pytest.raises(ValueError, match="Unknown mock printer profile"):
            create_app(profile="ender")


class TestMain:
    def test_serves_the_u1_profile_with_environment_overrides(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        served: dict = {}
        monkeypatch.setattr(
            "uvicorn.run", lambda app, **kwargs: served.update(app=app, **kwargs)
        )
        monkeypatch.setattr(sys, "argv", ["mock", "--profile", "snapmaker_u1"])
        monkeypatch.setenv("MOCK_U1_PORT", "8099")
        monkeypatch.setenv("MOCK_U1_API_KEY", "key")

        main()

        assert (served["port"], served["app"].u1.api_key) == (8099, "key")
