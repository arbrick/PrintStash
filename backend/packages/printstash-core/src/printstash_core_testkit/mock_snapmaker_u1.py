# pyright: basic
"""The ``snapmaker_u1`` profile of the mock Moonraker service.

Four toolheads, ``print_task_config``, the extruder map and its guards, the stock
camera, and ``/__mock/*`` controls with one fault per condition a send has to
survive. The command names and keys are not verified against real firmware.
"""

from __future__ import annotations

import asyncio
import base64
import time
from typing import Any, Literal, Optional
from urllib.parse import parse_qsl

from fastapi import FastAPI, Request, Response, WebSocket
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException

from .mock_printer import MockState, serve_websocket
from .print_sim import COMPLETE, PAUSED, PRINTING, STANDBY

PROFILE = "snapmaker_u1"
EXTRUDERS = ("extruder", "extruder1", "extruder2", "extruder3")
IDENTITY_MAP = (0, 1, 2, 3)
TOTAL_LAYERS = 138
BED_AMBIENT = 24.0
TOOL_AMBIENT = 25.0
MAP_REFUSED = "not allowed to set extruder map during printing!"
VERIFY_QUERY = "print_task_config=extruder_map_table"
CAMERA_JPEG = base64.b64decode(
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAP//////////////////////////////////////////"
    "////////////////////////////////////////////wAALCAABAAEBAREA/8QAFAABAAAAAAAA"
    "AAAAAAAAAAAAA//EABQQAQAAAAAAAAAAAAAAAAAAAAD/2gAIAQEAAD8AN//Z"
)

OTHER_FILE = "other_client.gcode"
BUSY_MESSAGE = "Printer is not ready to start a new print job."
# Settable, but left out of GET /__mock/state: its v1 schema closes the fault set.
_UNREPORTED_FAULTS = {"busy_start_400", "other_client_at_start", "busy_at_start"}
_SEND = "mock_u1.send"
_LOG_ENTRY = "mock_u1.log_entry"


class Faults(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    reject_map: bool = False
    ignore_map: bool = False
    fail_map_after_n: Optional[int] = Field(None, ge=0)
    reject_upload: bool = False
    stall_upload: bool = False
    reject_start: bool = False
    start_500: bool = False
    drop_start_response: bool = False
    start_lag: Optional[float] = Field(None, ge=0, allow_inf_nan=False)
    busy_after_upload: bool = False
    busy_after_map: bool = False
    busy_start_400: bool = False
    other_client_at_start: bool = False
    busy_at_start: bool = False
    empty_slot_after_upload: Optional[int] = Field(None, ge=0, le=3)
    fail_verify_query: bool = False
    keep_map_after_print: bool = False


class FilamentPatch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    type: list[str] = Field(default_factory=list, min_length=4, max_length=4)
    color_rgba: list[str] = Field(default_factory=list, min_length=4, max_length=4)
    exist: list[bool] = Field(default_factory=list, min_length=4, max_length=4)


class StatePatch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    print_state: Literal[
        "standby", "printing", "paused", "complete", "cancelled", "error"
    ] = "standby"
    webhooks_state: Literal["ready", "startup", "shutdown", "error"] = "ready"
    idle_timeout_state: Literal["Ready", "Idle", "Printing"] = "Ready"
    faults: Faults = Field(default_factory=Faults)
    filament: FilamentPatch = Field(default_factory=FilamentPatch)


class U1State(MockState):
    """U1 printer state; ``reset`` returns everything but the settings to boot."""

    def __init__(
        self,
        *,
        total_mm: float,
        total_seconds: float,
        print_seconds: float,
        api_key: Optional[str] = None,
    ) -> None:
        self._settings = {
            "total_mm": total_mm,
            "total_seconds": total_seconds,
            "print_seconds": print_seconds,
            "api_key": api_key,
        }
        self.released = asyncio.Event()
        self.reset()

    def reset(self) -> None:
        self.released.set()
        super().__init__(**self._settings)
        self.released = asyncio.Event()
        self.files = []
        self.file_contents = {}
        self.log: list[dict] = []
        self.faults = Faults()
        self.extruder_map = list(IDENTITY_MAP)
        self.webhooks_state = "ready"
        self.idle_override: Optional[str] = None
        self.filament_type = ["PLA", "PLA", "PLA", "PETG"]
        self.filament_vendor = ["Snapmaker", "Snapmaker", "Snapmaker", "Generic"]
        self.filament_color = ["F5F5F0FF", "1F2328FF", "C62D2DFF", "1C6FC6FF"]
        self.filament_exist = [True, True, True, True]
        self.camera_awake = False
        self.light = 0
        self.temperatures = {name: TOOL_AMBIENT for name in EXTRUDERS}
        self.temperatures["heater_bed"] = BED_AMBIENT
        self._heated_at = time.monotonic()
        self._lagged_start: Optional[tuple[float, str]] = None

    # -- simulation ---------------------------------------------------------

    @property
    def lagging(self) -> bool:
        return self._lagged_start is not None

    def tick(self) -> float:
        """Advance time-driven state and return the print progress."""
        now = time.monotonic()
        blend = 1 - 0.8 ** (now - self._heated_at)
        self._heated_at = now
        for name, current in self.temperatures.items():
            ambient = BED_AMBIENT if name == "heater_bed" else TOOL_AMBIENT
            goal = max(self.heater_targets.get(name, 0.0), ambient)
            self.temperatures[name] = current + (goal - current) * blend
        if self._lagged_start and now >= self._lagged_start[0]:
            self._begin(self._lagged_start[1])
        was_printing = self.sim.state == PRINTING
        progress = self.sim.progress()
        if was_printing and self.sim.state == COMPLETE:
            self._record_job("completed", self.sim.total_seconds, self.sim.total_mm)
            self._end_print()
        return progress

    def _begin(self, filename: str) -> None:
        self._lagged_start = None
        self.sim.start(filename)
        self.heater_targets["heater_bed"] = 65.0
        self.heater_targets[EXTRUDERS[self.extruder_map[0]]] = 220.0

    def start(self, filename: str) -> None:
        lag = self.faults.start_lag
        if self._lagged_start:
            self._lagged_start = (self._lagged_start[0], filename)
        elif lag:
            self.faults.start_lag = None
            self._force(STANDBY)
            self._lagged_start = (time.monotonic() + lag, filename)
        else:
            self.faults.start_lag = None
            self._begin(filename)

    def cancel(self) -> None:
        if not (self.sim.is_active() or self.lagging):
            return
        if self._lagged_start:
            self.sim.filename = self._lagged_start[1]
            self._lagged_start = None
            self.sim.state = PRINTING
        self.sim.cancel()
        used = self.sim.filament_used()
        self._record_job("cancelled", self.sim.elapsed(), used)
        self._end_print()

    def emergency_stop(self) -> None:
        self._lagged_start = None
        self.sim.fail("")
        self._end_print()

    def _end_print(self) -> None:
        self.heater_targets.clear()
        if not self.faults.keep_map_after_print:
            self.extruder_map = list(IDENTITY_MAP)

    def _record_job(self, status: str, duration: float, filament: float) -> None:
        self.history.insert(
            0,
            {
                "filename": self.sim.filename,
                "status": status,
                "print_duration": duration,
                "end_time": time.time(),
                "filament_used": filament,
            },
        )

    def _force(self, print_state: str) -> None:
        """Put the printer in a state as if another client or the firmware did."""
        self._lagged_start = None
        if print_state in (PRINTING, PAUSED) and self.sim.is_active():
            if print_state == PAUSED:
                self.sim.pause()
            else:
                self.sim.resume()
            return
        # No clock: a forced print stays busy until something ends it.
        self.sim._started = None
        self.sim._accumulated = (
            self.sim.total_seconds if print_state == COMPLETE else 0.0
        )
        if print_state in (PRINTING, PAUSED, STANDBY):
            self.sim.filename = ""
        self.sim.state = print_state

    # -- G-code -------------------------------------------------------------

    def run_gcode(self, script: str) -> None:
        words = script.split()
        command = words[0].upper()
        params = {
            key.upper(): value
            for key, sep, value in (word.partition("=") for word in words[1:])
            if sep
        }
        letters = {word[0].upper(): word[1:] for word in words[1:] if "=" not in word}
        if command == "SET_PRINT_EXTRUDER_MAP":
            self._write_map(params)
        elif command == "SET_LED" and params.get("WHITE") in ("0", "1"):
            self.light = int(params["WHITE"])
        elif command in ("M220", "M106", "M140", "M104"):
            try:
                value = float(letters["S"])
                tool = EXTRUDERS[int(letters.get("T", "0"))]
            except KeyError, ValueError, IndexError:
                return
            if command == "M220":
                self.speed_factor = value / 100
            elif command == "M106":
                self.fan_speed = value / 255
            else:
                self.heater_targets["heater_bed" if command == "M140" else tool] = value

    def _write_map(self, params: dict[str, str]) -> None:
        indices = [params.get("CONFIG_EXTRUDER"), params.get("MAP_EXTRUDER")]
        if not all(index in ("0", "1", "2", "3") for index in indices):
            raise ValueError("invalid extruder index")
        config, mapped = (int(str(index)) for index in indices)
        if self.sim.is_active() or self.faults.reject_map:
            raise ValueError(MAP_REFUSED)
        if self.faults.fail_map_after_n == 0:
            self.faults.fail_map_after_n = None
            raise ValueError(MAP_REFUSED)
        if self.faults.fail_map_after_n is not None:
            self.faults.fail_map_after_n -= 1
        if not self.faults.ignore_map:
            self.extruder_map[config] = mapped
        if self.faults.busy_after_map and config == 3:
            self.faults.busy_after_map = False
            self._force(PRINTING)

    def after_upload(self) -> None:
        if self.faults.busy_after_upload:
            self.faults.busy_after_upload = False
            self._force(PRINTING)
        slot = self.faults.empty_slot_after_upload
        if slot is not None:
            self.faults.empty_slot_after_upload = None
            self.filament_exist[slot] = False

    # -- views --------------------------------------------------------------

    @property
    def idle_timeout_state(self) -> str:
        if self.idle_override:
            return self.idle_override
        return "Printing" if self.sim.state == PRINTING else "Ready"

    def status(self, objects=None) -> dict[str, Any]:
        progress = self.tick()
        active = self.sim.is_active()
        active_tool = EXTRUDERS[self.extruder_map[0]] if active else EXTRUDERS[0]

        def heater(name: str) -> dict[str, float]:
            return {
                "temperature": round(self.temperatures[name], 2),
                "target": self.heater_targets.get(name, 0.0),
            }

        status: dict[str, Any] = {
            "webhooks": {
                "state": self.webhooks_state,
                "state_message": "Printer is ready"
                if self.webhooks_state == "ready"
                else f"Klipper state: {self.webhooks_state}",
            },
            "print_stats": {
                "state": self.sim.state,
                "filename": self.sim.filename,
                "print_duration": round(self.sim.elapsed(), 2),
                "message": "",
                "info": {
                    "current_layer": int(progress * TOTAL_LAYERS),
                    "total_layer": TOTAL_LAYERS,
                },
            },
            "virtual_sdcard": {"progress": progress},
            "display_status": {"progress": progress},
            "pause_resume": {"is_paused": self.sim.state == PAUSED},
            "heater_bed": heater("heater_bed"),
            "toolhead": {
                "extruder": active_tool,
                "position": self.position.copy(),
                "homed_axes": "xyz" if active else "".join(sorted(self.homed_axes)),
            },
            "gcode_move": {
                "gcode_position": self.position.copy(),
                "absolute_coordinates": self.absolute_coordinates,
                "absolute_extrude": self.absolute_extrude,
                "speed_factor": self.speed_factor,
                "extrude_factor": self.extrude_factor,
            },
            "fan": {"speed": self.fan_speed or 0.0},
            "idle_timeout": {"state": self.idle_timeout_state},
            **{
                name: {
                    **heater(name),
                    "state": "ACTIVATE" if name == active_tool else "PARKED",
                }
                for name in EXTRUDERS
            },
            "print_task_config": {
                "filament_type": self.filament_type.copy(),
                "filament_vendor": self.filament_vendor.copy(),
                "filament_color_rgba": self.filament_color.copy(),
                "filament_exist": self.filament_exist.copy(),
                # Real firmware reports 32 entries; only the first 4 are meaningful.
                "extruder_map_table": [*self.extruder_map, *([0] * 28)],
            },
            "led cavity_led": {"color_data": [[0, 0, 0, self.light]]},
        }
        if objects is None:
            return status
        return {
            name: status[name]
            if fields is None
            else {field: status[name].get(field) for field in fields}
            for name, fields in objects.items()
            if name in status
        }

    def snapshot(self) -> dict[str, Any]:
        progress = self.tick()
        return {
            "profile": PROFILE,
            "print_state": self.sim.state,
            "filename": self.sim.filename,
            "progress": progress,
            "extruder_map_table": self.extruder_map.copy(),
            "files": [entry["path"] for entry in self.files],
            "webhooks_state": self.webhooks_state,
            "idle_timeout_state": self.idle_timeout_state,
            "faults": self.faults.model_dump(exclude=_UNREPORTED_FAULTS),
            "camera_awake": self.camera_awake,
        }

    def apply(self, patch: StatePatch) -> None:
        given = patch.model_fields_set
        if "print_state" in given:
            self._force(patch.print_state)
        if "webhooks_state" in given:
            self.webhooks_state = patch.webhooks_state
        if "idle_timeout_state" in given:
            self.idle_override = patch.idle_timeout_state
        if "faults" in given:
            self.faults = self.faults.model_copy(
                update=patch.faults.model_dump(exclude_unset=True)
            )
        for key in patch.filament.model_fields_set:
            target = "filament_color" if key == "color_rgba" else f"filament_{key}"
            setattr(self, target, list(getattr(patch.filament, key)))

    def log_gcode(self, line: str, *, accepted: bool, during_lag: bool) -> None:
        entry = {
            "seq": len(self.log) + 1,
            "kind": "gcode",
            "script": line,
            "accepted": accepted,
        }
        if during_lag:
            entry["during_lag"] = True
        self.log.append(entry)


def _error(status: int, message: str) -> JSONResponse:
    return JSONResponse(
        {"error": {"code": status, "message": message}}, status_code=status
    )


def _ok(result: Any) -> JSONResponse:
    return JSONResponse({"result": result})


def _connection(request: Request) -> Any:
    """The server's per-request cycle, which owns the socket; ``None`` in-process."""
    return getattr(request.scope.get(_SEND), "__self__", None)


class _U1App(FastAPI):
    """Auth, clock and request log as plain ASGI, so no body is read early."""

    def __init__(self, state: U1State) -> None:
        super().__init__()
        self.u1 = state

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await super().__call__(scope, receive, send)
            return
        path, method = scope["path"], scope["method"]
        control = path.startswith("/__mock/")
        entry: Optional[dict] = None
        self.u1.tick()
        if not control and method != "GET" and path != "/printer/gcode/script":
            entry = {
                "seq": len(self.u1.log) + 1,
                "kind": "request",
                "method": method,
                "path": path,
                "query": dict(parse_qsl(scope["query_string"].decode())),
                "status": None,
            }
            if path == "/printer/print/start" and self.u1.lagging:
                entry["during_lag"] = True
            self.u1.log.append(entry)

        async def logged_send(message) -> None:
            if (
                entry is not None
                and message["type"] == "http.response.start"
                and not entry.get("dropped")
            ):
                entry["status"] = message["status"]
            await send(message)

        scope = {**scope, _SEND: send, _LOG_ENTRY: entry}
        required = self.u1.api_key
        supplied = dict(scope["headers"]).get(b"x-api-key")
        if required and not control and supplied != required.encode():
            await _error(401, "Unauthorized")(scope, receive, logged_send)
            return
        await super().__call__(scope, receive, logged_send)


def create_u1_app(state: U1State) -> FastAPI:
    app = _U1App(state)

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException) -> JSONResponse:
        return _error(exc.status_code, str(exc.detail))

    @app.exception_handler(RequestValidationError)
    async def invalid_request(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return _error(400, "invalid request")

    @app.get("/server/info")
    async def server_info() -> JSONResponse:
        return _ok({"klippy_state": "ready", "moonraker_version": "mock-u1"})

    @app.get("/printer/info")
    async def printer_info() -> JSONResponse:
        return _ok({"hostname": "mock-u1", "state": "ready"})

    @app.get("/printer/objects/query")
    async def query(request: Request) -> JSONResponse:
        if state.faults.fail_verify_query and request.url.query == VERIFY_QUERY:
            state.faults.fail_verify_query = False
            return _error(500, "query failed")
        params = request.query_params
        objects = {
            name: fields.split(",") if fields else None
            for name, fields in params.items()
        }
        return _ok({"status": state.status(objects if params else None)})

    @app.post("/server/files/upload")
    async def upload(request: Request) -> Response:
        if state.faults.stall_upload:
            state.faults.stall_upload = False
            await _stall(request, state.released)
            return _error(500, "upload stalled")
        if state.faults.reject_upload:
            return _error(500, "upload failed")
        form = await request.form()
        upload_file = form.get("file")
        if (
            not isinstance(upload_file, UploadFile)
            or not upload_file.filename
            or form.get("root", "gcodes") != "gcodes"
        ):
            return _error(400, "invalid upload")
        name = upload_file.filename
        content = await upload_file.read()
        print_now = str(form.get("print", "")).lower() == "true"
        if print_now and state.sim.is_active():
            return _error(400, "Printer is busy")
        state.file_contents[name] = content
        state.files = [f for f in state.files if f["path"] != name]
        state.files.append(
            {"path": name, "size": len(content), "modified": time.time()}
        )
        if print_now:
            state.start(name)
        state.after_upload()
        return JSONResponse(
            {
                "item": {"path": name, "root": "gcodes"},
                "print_started": print_now,
                "action": "create_file",
            },
            status_code=201,
        )

    @app.post("/printer/print/start")
    async def print_start(request: Request, filename: str = "") -> Response:
        if state.faults.start_500:
            state.faults.start_500 = False
            return _error(500, "start failed")
        if state.faults.reject_start:
            return _error(400, "start refused")
        if state.faults.other_client_at_start or state.faults.busy_at_start:
            answer_ok = state.faults.other_client_at_start
            state.faults.other_client_at_start = False
            state.faults.busy_at_start = False
            state.file_contents.setdefault(OTHER_FILE, b"G28\n")
            state.start(OTHER_FILE)
            if answer_ok:
                return _ok("ok")
        if state.sim.is_active():
            if state.faults.busy_start_400:
                return _error(400, "Printer is busy")
            return _ok({"state": "error", "message": BUSY_MESSAGE})
        if filename not in state.file_contents:
            return _error(404, "File not found")
        drop = state.faults.drop_start_response
        state.start(filename)
        if drop:
            state.faults.drop_start_response = False
            _drop(request)
        return _ok("ok")

    @app.post("/printer/print/pause")
    async def print_pause() -> JSONResponse:
        state.pause()
        return _ok("ok")

    @app.post("/printer/print/resume")
    async def print_resume() -> JSONResponse:
        state.resume()
        return _ok("ok")

    @app.post("/printer/print/cancel")
    async def print_cancel() -> JSONResponse:
        state.cancel()
        return _ok("ok")

    @app.post("/printer/emergency_stop")
    async def emergency_stop() -> JSONResponse:
        state.emergency_stop()
        return _ok("ok")

    @app.post("/printer/gcode/script")
    async def gcode_script(script: str) -> JSONResponse:
        for line in filter(None, (part.strip() for part in script.splitlines())):
            during_lag = state.lagging
            try:
                state.run_gcode(line)
            except ValueError as exc:
                state.log_gcode(line, accepted=False, during_lag=during_lag)
                return _error(400, str(exc))
            state.log_gcode(line, accepted=True, during_lag=during_lag)
        return _ok("ok")

    @app.get("/server/files/list")
    async def files_list(root: str = "gcodes") -> JSONResponse:
        return _ok(state.files if root == "gcodes" else [])

    @app.delete("/server/files/gcodes/{path:path}")
    async def delete_file(path: str) -> JSONResponse:
        state.files = [f for f in state.files if f["path"] != path]
        state.file_contents.pop(path, None)
        return _ok({"item": {"path": path, "root": "gcodes"}})

    @app.get("/server/history/list")
    async def history_list(limit: int = 50) -> JSONResponse:
        return _ok({"jobs": state.history[:limit], "count": len(state.history)})

    @app.get("/server/files/camera/monitor.jpg")
    async def camera_frame() -> Response:
        if not state.camera_awake:
            return _error(404, "File not found")
        return Response(CAMERA_JPEG, media_type="image/jpeg")

    @app.get("/__mock/gcode-log")
    async def gcode_log() -> JSONResponse:
        return JSONResponse({"entries": state.log})

    @app.get("/__mock/state")
    async def get_state() -> JSONResponse:
        return JSONResponse(state.snapshot())

    @app.post("/__mock/state")
    async def set_state(request: Request) -> JSONResponse:
        try:
            patch = StatePatch.model_validate_json(await request.body())
        except ValidationError as exc:
            return _error(422, str(exc))
        state.apply(patch)
        return JSONResponse(state.snapshot())

    @app.post("/__mock/reset")
    async def reset() -> JSONResponse:
        state.reset()
        return JSONResponse({"ok": True})

    @app.websocket("/websocket")
    async def websocket(ws: WebSocket) -> None:
        async def camera(msg: dict, authenticated: bool) -> bool:
            if msg.get("method") != "camera.start_monitor":
                return False
            reply: dict[str, Any] = {"jsonrpc": "2.0", "id": msg.get("id")}
            if authenticated or ws.headers.get("X-Api-Key") == state.api_key:
                state.camera_awake = True
                reply["result"] = {"state": "success"}
            else:
                reply["error"] = {"code": 401, "message": "unauthorized"}
            await ws.send_json(reply)
            return True

        await serve_websocket(ws, state, camera)

    return app


async def _stall(request: Request, released: asyncio.Event) -> None:
    """Neither read nor answer until a reset or the client hanging up."""
    cycle = _connection(request)
    while not released.is_set():
        if cycle is not None and (cycle.disconnected or cycle.transport.is_closing()):
            return
        try:
            await asyncio.wait_for(released.wait(), 0.1)
        except TimeoutError:
            pass
    _close(request)


def _close(request: Request) -> None:
    cycle = _connection(request)
    if cycle is not None:
        cycle.disconnected = True
        cycle.transport.close()


def _drop(request: Request) -> None:
    entry = request.scope.get(_LOG_ENTRY)
    if entry is not None:
        entry["dropped"] = True
    if _connection(request) is None:
        raise ConnectionResetError("start response dropped")
    _close(request)
