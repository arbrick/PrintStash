"""The mock Snapmaker U1 on a loopback socket, with its test controls."""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager

import httpx

from tests.fakes.mock_printer import create_app
from tests.fakes.server import start_server

IDENTITY = [0, 1, 2, 3]


def map_lines(full: list[int]) -> list[str]:
    return [
        f"SET_PRINT_EXTRUDER_MAP CONFIG_EXTRUDER={i} MAP_EXTRUDER={tool}"
        for i, tool in enumerate(full)
    ]


class MockU1:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url
        self.http = httpx.Client(base_url=base_url, timeout=5)

    def state(self) -> dict:
        return self.http.get("/__mock/state").json()

    def patch(self, **body: object) -> None:
        self.http.post("/__mock/state", json=body).raise_for_status()

    def fault(self, **faults: object) -> None:
        self.patch(faults=faults)

    def log(self) -> list[dict]:
        return self.http.get("/__mock/gcode-log").json()["entries"]

    def events(self) -> list[str]:
        """The log as G-code lines and ``METHOD path`` strings, in order."""
        return [
            entry["script"]
            if entry["kind"] == "gcode"
            else f"{entry['method']} {entry['path']}"
            for entry in self.log()
        ]

    def writes(self) -> list[tuple[str, bool]]:
        return [
            (entry["script"], entry["accepted"])
            for entry in self.log()
            if entry["kind"] == "gcode"
        ]

    def map(self) -> list[int]:
        return self.state()["extruder_map_table"]

    def put_file(self, name: str) -> None:
        self.http.post(
            "/server/files/upload",
            data={"root": "gcodes", "print": "false"},
            files={"file": (name, b"G28\n")},
        ).raise_for_status()

    def dirty_map(self, full: list[int]) -> None:
        for line in map_lines(full):
            self.http.post(
                "/printer/gcode/script", params={"script": line}
            ).raise_for_status()

    def print_file(self, name: str) -> None:
        self.put_file(name)
        self.http.post(
            "/printer/print/start", params={"filename": name}
        ).raise_for_status()

    def wait_for_state(self, expected: str) -> None:
        deadline = time.monotonic() + 5
        while self.state()["print_state"] != expected:
            assert time.monotonic() < deadline, self.state()
            time.sleep(0.05)


@contextmanager
def running_u1(**kwargs: object) -> Iterator[MockU1]:
    app, _ = create_app(profile="snapmaker_u1", **{"print_seconds": 60, **kwargs})
    server = start_server(app)
    mock = MockU1(server.base_url)
    try:
        yield mock
    finally:
        mock.http.post("/__mock/reset")
        mock.http.close()
        server.stop()
