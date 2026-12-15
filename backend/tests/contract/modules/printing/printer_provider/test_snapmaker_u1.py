"""The Snapmaker U1 provider against the mock U1, over a real socket.

The send sequence moves a physical machine, so what matters is the order of the
writes the printer actually received and the map it is left holding.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from printstash_core.printers import (
    ProviderError,
    ToolMapClient,
    ToolMapSequenceError,
    printer_status_ready,
)
from printstash_core.printers.moonraker import MoonrakerHTTPError

from app.modules.printing.printer_provider import (
    MoonrakerProvider,
    SnapmakerU1Provider,
    build_provider_registry,
    get_provider_client,
)
from tests.factories import printer_config
from tests.fakes.snapmaker_u1 import IDENTITY, MockU1, map_lines, running_u1

NAME = "part.gcode"
START = "POST /printer/print/start"
UPLOAD = "POST /server/files/upload"


@pytest.fixture
def u1() -> Iterator[MockU1]:
    with running_u1() as mock:
        yield mock


def _provider(mock_url: str, variant: str | None = "snapmaker_u1"):
    printer = printer_config(moonraker_url=mock_url, provider_variant=variant)
    return get_provider_client(printer, registry=build_provider_registry())


def _send(u1: MockU1, tool_map=(2, 0), **kwargs) -> BaseException | None:
    u1.put_file(NAME)

    async def run() -> None:
        await _provider(u1.base_url).start_with_tool_map(NAME, list(tool_map), **kwargs)

    try:
        asyncio.run(run())
    except Exception as exc:  # noqa: BLE001 - the test inspects what was raised
        return exc
    return None


def _code(exc: BaseException | None) -> str | None:
    assert isinstance(exc, ProviderError), exc
    return exc.code


def _after_upload(u1: MockU1) -> list[str]:
    events = u1.events()
    return events[events.index(UPLOAD) + 1 :]


class TestConstruction:
    @pytest.mark.parametrize("variant", [None, "generic", "elegoo_neptune4"])
    def test_other_variants_are_not_tool_map_clients(self, variant) -> None:
        provider = _provider("http://printer.invalid", variant)

        assert not isinstance(provider, ToolMapClient)
        assert not isinstance(provider.client, ToolMapClient)
        assert provider.capabilities.requires_ready_before_send is False

    def test_from_config_carries_the_variant_to_both_clients(self) -> None:
        provider = _provider("http://printer.invalid")

        assert isinstance(provider, SnapmakerU1Provider)
        assert isinstance(provider, ToolMapClient)
        assert provider.client.config.variant == "snapmaker_u1"
        assert provider.capabilities.requires_ready_before_send is True

    def test_the_direct_constructor_carries_the_variant(self) -> None:
        provider = MoonrakerProvider("http://printer.invalid", None, "elegoo_neptune4")

        assert provider.client.config.variant == "elegoo_neptune4"


class TestStatus:
    def test_reports_the_four_toolheads_without_spoolman(self, u1: MockU1) -> None:
        snapshot_status = asyncio.run(_provider(u1.base_url).query_status())
        status = snapshot_status["result"]["status"]

        assert [tool["tool_key"] for tool in status["material_tools"]] == [
            "tool0",
            "tool1",
            "tool2",
            "tool3",
        ]
        assert [
            (s["material_type"], s["material_brand"], s["color_hex"], s["state"])
            for s in status["material_slots"]
        ] == [
            ("PLA", "Snapmaker", "#F5F5F0", "loaded"),
            ("PLA", "Snapmaker", "#1F2328", "loaded"),
            ("PLA", "Snapmaker", "#C62D2D", "loaded"),
            ("PETG", "Generic", "#1C6FC6", "loaded"),
        ]
        assert all(name in status for name in ("extruder1", "extruder2", "extruder3"))

    def test_the_websocket_path_publishes_only_the_four_slots(self, u1: MockU1) -> None:
        frames: list[dict] = []

        async def run() -> None:
            stop = asyncio.Event()

            async def on_status(status: dict) -> None:
                frames.append(status)
                stop.set()

            await _provider(u1.base_url).client.subscribe(on_status, stop_event=stop)

        asyncio.run(run())

        assert len(frames[0]["material_slots"]) == 4
        assert len(frames[0]["material_tools"]) == 4

    @pytest.mark.parametrize(
        "state",
        [
            {"print_state": "printing"},
            {"print_state": "paused"},
            {"webhooks_state": "startup"},
            {"idle_timeout_state": "Printing"},
        ],
    )
    def test_any_busy_signal_makes_the_u1_not_ready(
        self, u1: MockU1, state: dict
    ) -> None:
        provider = _provider(u1.base_url)
        u1.patch(**state)

        status = asyncio.run(provider.query_status())

        assert printer_status_ready(provider, status) is False

    def test_the_generic_rule_ignores_u1_signals(self, u1: MockU1) -> None:
        u1.patch(webhooks_state="startup", idle_timeout_state="Printing")
        generic = _provider(u1.base_url, "generic")

        status = asyncio.run(generic.query_status())

        assert printer_status_ready(generic, status) is True


class TestSend:
    def test_writes_all_four_entries_then_starts(self, u1: MockU1) -> None:
        assert _send(u1) is None

        assert _after_upload(u1) == [*map_lines([2, 0, 1, 3]), START]
        assert u1.state()["print_state"] == "printing"
        assert u1.map() == [2, 0, 1, 3]

    def test_the_map_returns_to_identity_when_the_print_ends(self) -> None:
        with running_u1(print_seconds=0.3) as u1:
            assert _send(u1) is None
            u1.wait_for_state("complete")

            assert u1.map() == IDENTITY

    def test_takes_the_command_lock_once(self, u1: MockU1) -> None:
        provider = _provider(u1.base_url)
        client = provider.client
        taken: list[object] = []
        original = client._command_lock

        def counting():
            taken.append(None)
            return original()

        client._command_lock = counting
        u1.put_file(NAME)

        asyncio.run(provider.start_with_tool_map(NAME, [2, 0]))

        assert len(taken) == 1

    @pytest.mark.parametrize("after", [0, 2])
    def test_a_failed_map_write_resets_to_identity(
        self, u1: MockU1, after: int
    ) -> None:
        u1.fault(fail_map_after_n=after)

        assert _code(_send(u1)) == "printer_map_rejected"

        assert START not in u1.events()
        assert u1.writes()[after][1] is False
        assert u1.writes()[after + 1 :] == [
            (line, True) for line in map_lines(IDENTITY)
        ]
        assert u1.map() == IDENTITY

    def test_a_failing_reset_keeps_the_original_code(self, u1: MockU1) -> None:
        u1.fault(reject_map=True)

        assert _code(_send(u1)) == "printer_map_rejected"

        assert START not in u1.events()
        assert [accepted for _line, accepted in u1.writes()] == [False] * 5

    @pytest.mark.parametrize("fault", ["ignore_map", "fail_verify_query"])
    def test_an_unverified_map_never_starts(self, u1: MockU1, fault: str) -> None:
        u1.fault(**{fault: True})

        assert _code(_send(u1)) == "printer_map_verify_failed"

        assert START not in u1.events()
        assert [line for line, _ok in u1.writes()[4:]] == map_lines(IDENTITY)
        assert u1.map() == IDENTITY

    def test_a_definitely_rejected_start_resets_the_map(self, u1: MockU1) -> None:
        u1.fault(reject_start=True)

        error = _send(u1)

        assert _code(error) == "provider_transport_error"
        assert isinstance(error.__cause__, MoonrakerHTTPError)
        assert error.__cause__.status == 400
        assert _after_upload(u1)[4:] == [START, *map_lines(IDENTITY)]
        assert u1.map() == IDENTITY

    @pytest.mark.parametrize("fault", [{}, {"busy_start_400": True}])
    def test_a_start_refused_by_a_busy_printer_leaves_the_other_print_alone(
        self, u1: MockU1, fault: dict
    ) -> None:
        u1.fault(busy_at_start=True, **fault)

        error = _send(u1)

        assert isinstance(error, ProviderError)
        assert isinstance(error.__cause__, MoonrakerHTTPError)
        if not fault:
            assert error.__cause__.status == 200
            assert "not ready to start a new print job" in str(error.__cause__)
        assert u1.events().count(START) == 1
        assert [line for line, _ok in u1.writes()] == map_lines([2, 0, 1, 3])
        assert u1.map() == [2, 0, 1, 3]
        assert u1.state()["filename"] == "other_client.gcode"

    def test_an_idle_printer_answering_with_the_error_body_is_reset(
        self, u1: MockU1, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def refuse(self, *args, **kwargs):
            if args[1] == "/printer/print/start":
                return {"result": {"state": "error", "message": "Not ready"}}
            return await original(self, *args, **kwargs)

        from printstash_core.printers.moonraker import MoonrakerClient

        original = MoonrakerClient._request
        monkeypatch.setattr(MoonrakerClient, "_request", refuse)

        error = _send(u1)

        assert isinstance(error, ProviderError)
        assert "Not ready" in str(error.__cause__)
        assert START not in u1.events()
        assert u1.writes()[4:] == [(line, True) for line in map_lines(IDENTITY)]
        assert u1.map() == IDENTITY

    def test_a_different_file_after_an_accepted_start_is_a_rejection(
        self, u1: MockU1
    ) -> None:
        u1.fault(other_client_at_start=True)

        error = _send(u1)

        assert isinstance(error, ProviderError)
        assert isinstance(error.__cause__, MoonrakerHTTPError)
        assert u1.events().count(START) == 1
        assert [line for line, _ok in u1.writes()] == map_lines([2, 0, 1, 3])
        assert u1.map() == [2, 0, 1, 3]

    def test_the_mapped_success_path_still_verifies_the_first_four_entries(
        self, u1: MockU1
    ) -> None:
        assert _send(u1) is None

        assert u1.state()["filename"] == NAME
        assert u1.map() == [2, 0, 1, 3]
        assert [line for line, _ok in u1.writes()] == map_lines([2, 0, 1, 3])

    @pytest.mark.parametrize(
        ("fault", "printing"), [("drop_start_response", True), ("start_500", False)]
    )
    def test_nothing_is_written_after_an_unknown_start(
        self, u1: MockU1, fault: str, printing: bool
    ) -> None:
        u1.fault(**{fault: True})

        assert _code(_send(u1)) == "provider_transport_error"

        assert u1.events()[-1] == START
        assert u1.map() == [2, 0, 1, 3]
        assert (u1.state()["print_state"] == "printing") is printing

    def test_a_print_started_during_the_upload_writes_nothing(self, u1: MockU1) -> None:
        u1.fault(busy_after_upload=True)

        assert _code(_send(u1)) == "printer_not_ready"

        assert u1.writes() == []
        assert START not in u1.events()

    def test_a_slot_emptied_during_the_upload_writes_nothing(self, u1: MockU1) -> None:
        u1.fault(empty_slot_after_upload=1)

        assert _code(_send(u1, (1,))) == "printer_slot_mismatch"

        assert u1.writes() == []

    def test_a_type_difference_fails_only_when_types_are_passed(
        self, u1: MockU1
    ) -> None:
        assert _code(_send(u1, (3,), filament_types=["PLA"])) == "printer_slot_mismatch"
        assert u1.writes() == []
        assert _send(u1, (3,), filament_types=None) is None

    def test_a_print_started_after_the_map_is_left_alone(self, u1: MockU1) -> None:
        u1.fault(busy_after_map=True)

        assert _code(_send(u1)) == "printer_not_ready"

        assert START not in u1.events()
        assert [line for line, _ok in u1.writes()] == map_lines([2, 0, 1, 3])
        assert u1.map() == [2, 0, 1, 3]

    @pytest.mark.parametrize(
        ("wanted", "written"),
        [
            ([False], []),
            ([True, False], [*map_lines([2, 0, 1, 3]), *map_lines(IDENTITY)]),
        ],
    )
    def test_a_cancelled_job_is_never_started(
        self, u1: MockU1, wanted: list[bool], written: list[str]
    ) -> None:
        answers = iter(wanted)

        async def still_wanted() -> bool:
            return next(answers)

        assert _code(_send(u1, still_wanted=still_wanted)) == "job_not_uploading"

        assert START not in u1.events()
        assert [line for line, _ok in u1.writes()] == written

    def test_returns_only_after_a_lagging_start_reads_printing(
        self, u1: MockU1
    ) -> None:
        u1.fault(start_lag=3)
        u1.put_file(NAME)

        async def run() -> tuple[float, object]:
            began = time.monotonic()
            first = asyncio.create_task(
                _provider(u1.base_url).start_with_tool_map(NAME, [2, 0])
            )
            await asyncio.sleep(0.5)
            second = asyncio.create_task(
                _provider(u1.base_url).start_with_tool_map(NAME, [1])
            )
            await first
            elapsed = time.monotonic() - began
            [outcome] = await asyncio.gather(second, return_exceptions=True)
            return elapsed, outcome

        elapsed, outcome = asyncio.run(run())

        assert elapsed >= 3
        assert _code(outcome) == "printer_not_ready"
        assert [line for line, _ok in u1.writes()] == map_lines([2, 0, 1, 3])

    def test_a_start_still_standby_after_the_poll_is_accepted(self, u1: MockU1) -> None:
        u1.fault(start_lag=15)

        began = time.monotonic()
        assert _send(u1) is None

        assert 10 <= time.monotonic() - began < 15
        assert u1.events()[-1] == START

    @pytest.mark.parametrize(
        "tool_map", [[True, 1], [0.0, 1], [1, 1], [], [0, 1, 2, 3, 0], [4]]
    )
    def test_an_invalid_map_sends_no_request(self, u1: MockU1, tool_map) -> None:
        with pytest.raises(ToolMapSequenceError) as raised:
            asyncio.run(_provider(u1.base_url).start_with_tool_map(NAME, tool_map))

        assert raised.value.code == "tool_map_invalid"
        assert u1.log() == []

    def test_reset_never_raises_when_the_printer_is_unreachable(self) -> None:
        asyncio.run(_provider("http://127.0.0.1:1").reset_tool_map())

    def test_reset_writes_nothing_while_printing(self, u1: MockU1) -> None:
        u1.patch(print_state="printing")

        asyncio.run(_provider(u1.base_url).reset_tool_map())

        assert u1.writes() == []


class TestUpload:
    def test_a_stalled_upload_leaves_no_partial_file(
        self, u1: MockU1, tmp_path: Path
    ) -> None:
        u1.fault(stall_upload=True)
        local = tmp_path / NAME
        local.write_bytes(b"G28\n")
        provider = _provider(u1.base_url)
        provider.client.upload_inactivity_timeout = 0.5

        began = time.monotonic()
        with pytest.raises(ProviderError) as raised:
            asyncio.run(provider.upload(local, NAME))

        assert raised.value.code == "provider_transport_error"
        assert time.monotonic() - began < 5
        assert f"DELETE /server/files/gcodes/{NAME}" in u1.events()
        assert u1.writes() == []

    def test_the_overall_deadline_bounds_a_stalled_upload(
        self, u1: MockU1, tmp_path: Path
    ) -> None:
        u1.fault(stall_upload=True)
        local = tmp_path / NAME
        local.write_bytes(b"G28\n")
        provider = _provider(u1.base_url)
        provider.client.upload_deadline_base = 0.5

        with pytest.raises(ProviderError):
            asyncio.run(provider.upload(local, NAME))

        assert f"DELETE /server/files/gcodes/{NAME}" in u1.events()

    def test_a_refused_upload_carries_the_http_status(
        self, u1: MockU1, tmp_path: Path
    ) -> None:
        u1.fault(reject_upload=True)
        local = tmp_path / NAME
        local.write_bytes(b"G28\n")

        with pytest.raises(ProviderError) as raised:
            asyncio.run(_provider(u1.base_url).upload(local, NAME))

        assert raised.value.__cause__.status == 500
