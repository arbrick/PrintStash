"""Pure tool-map rules and the U1 wire cases a mock printer does not produce.

A wrong answer here moves filament to the wrong toolhead, or resets the map
under a running print.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from printstash_core.printers.models import MoonrakerConfig, ToolMapSequenceError
from printstash_core.printers.moonraker import (
    MoonrakerError,
    MoonrakerFactory,
    MoonrakerHTTPError,
)
from printstash_core.printers.snapmaker_u1 import (
    SnapmakerU1Client,
    _material_slots,
    _normalize,
)
from printstash_core.printers.tool_map import (
    full_tool_map,
    slot_mismatch,
    validate_tool_map,
)

SLOTS = [
    {"slot_key": "tool0", "state": "loaded", "material_type": "PLA"},
    {"slot_key": "tool1", "state": "empty", "material_type": "PLA"},
    {"slot_key": "tool2", "state": "loaded", "material_type": None},
]


class _Printer:
    """An idle U1 whose start request answers with ``start_status``."""

    def __init__(self, start_status: int) -> None:
        self.start_status = start_status
        self.table = [0, 1, 2, 3]
        self.writes: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/printer/gcode/script":
            line = request.url.params["script"]
            self.writes.append(line)
            words = dict(word.split("=") for word in line.split()[1:])
            self.table[int(words["CONFIG_EXTRUDER"])] = int(words["MAP_EXTRUDER"])
            return httpx.Response(200, json={"result": "ok"})
        if path == "/printer/print/start":
            return httpx.Response(self.start_status, text="refused")
        return httpx.Response(
            200,
            json={
                "result": {
                    "status": {
                        "print_stats": {"state": "standby"},
                        "webhooks": {"state": "ready"},
                        "pause_resume": {"is_paused": False},
                        "idle_timeout": {"state": "Ready"},
                        "print_task_config": {
                            "filament_type": ["PLA"] * 4,
                            "extruder_map_table": self.table,
                        },
                    }
                }
            },
        )


def _client(handler: Any) -> SnapmakerU1Client:
    transport = httpx.MockTransport(handler)
    client = MoonrakerFactory(
        http_client_factory=lambda: httpx.AsyncClient(transport=transport)
    ).build(MoonrakerConfig("http://u1.local", variant="snapmaker_u1"))
    assert isinstance(client, SnapmakerU1Client)
    return client


class TestToolMap:
    def test_unused_tools_fill_the_remaining_entries_ascending(self) -> None:
        assert full_tool_map([2, 0]) == [2, 0, 1, 3]

    @pytest.mark.parametrize(
        "value", [None, "01", [], [True, 1], [0.0], [1, 1], [4], [-1], [0, 1, 2, 3, 0]]
    )
    def test_rejects_an_invalid_map(self, value: object) -> None:
        with pytest.raises(ToolMapSequenceError) as raised:
            validate_tool_map(value)

        assert raised.value.code == raised.value.action_code == "tool_map_invalid"

    def test_rejects_a_length_that_differs_from_the_filament_count(self) -> None:
        with pytest.raises(ToolMapSequenceError):
            validate_tool_map([0], filament_count=2)

    @pytest.mark.parametrize(
        ("tool_map", "types", "mismatch"),
        [
            ([0], [" pla "], False),
            ([0], ["PETG"], True),
            ([0], None, False),
            ([0], [None], False),
            ([2], ["PETG"], False),
            ([1], None, True),
            ([3], None, True),
        ],
    )
    def test_checks_the_mapped_slots(
        self, tool_map: list[int], types: list[str | None] | None, mismatch: bool
    ) -> None:
        assert slot_mismatch(SLOTS, tool_map, types) is mismatch


class TestStatusParsing:
    def test_fills_in_missing_colour_or_presence_keys(self) -> None:
        slots = _material_slots({"filament_color": ["ff0000ff", ""]})

        assert [s["color_hex"] for s in slots[:2]] == ["#FF0000", "#9CA3AF"]
        assert {s["state"] for s in slots} == {"loaded"}

    def test_a_pause_delta_only_overrides_the_state_while_paused(self) -> None:
        current = {
            "print_stats": {"state": "printing"},
            "pause_resume": {"is_paused": True},
        }
        paused = _normalize({"pause_resume": {"is_paused": True}}, current)
        current["pause_resume"] = {"is_paused": False}
        resumed = _normalize({"pause_resume": {"is_paused": False}}, current)

        assert paused["print_stats"]["state"] == "paused"
        assert resumed["print_stats"]["state"] == "printing"

    def test_a_status_without_task_config_degrades_to_tools_only(self) -> None:
        client = _client(
            lambda request: httpx.Response(200, json={"result": {"status": {}}})
        )

        status = asyncio.run(client.query_status())["result"]["status"]

        assert status["material_slots"] == []
        assert len(status["material_tools"]) == 4

    def test_ignores_the_active_spool_notification(self) -> None:
        assert _client(_Printer(200))._active_spool_update(7) is None


class TestStartOutcomes:
    @pytest.mark.parametrize(
        ("status", "reset"), [(400, True), (404, True), (409, True), (503, False)]
    )
    def test_only_a_definite_rejection_resets_the_map(
        self, status: int, reset: bool
    ) -> None:
        printer = _Printer(status)

        with pytest.raises(MoonrakerHTTPError) as raised:
            asyncio.run(_client(printer).start_with_tool_map("a.gcode", [1]))

        assert raised.value.status == status
        assert raised.value.body_excerpt == "refused"
        assert len(printer.writes) == (8 if reset else 4)

    def test_a_transport_error_on_start_never_resets(self) -> None:
        printer = _Printer(200)

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/printer/print/start":
                raise httpx.ReadTimeout("slow", request=request)
            return printer(request)

        with pytest.raises(MoonrakerError) as raised:
            asyncio.run(_client(handler).start_with_tool_map("a.gcode", [1]))

        assert not isinstance(raised.value, MoonrakerHTTPError)
        assert len(printer.writes) == 4
