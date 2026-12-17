"""Snapmaker U1 variant of the Moonraker client.

Object keys and G-code come from third-party clients and the U1 mock; none are
verified against real firmware.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx

from .models import ToolMapSequenceError
from .moonraker import (
    MOONRAKER_CAPABILITIES,
    SUBSCRIPTIONS,
    MoonrakerClient,
    MoonrakerError,
    MoonrakerHTTPError,
)
from .readiness import (
    IDLE_PRINT_STATES,
    print_state,
    printer_status_ready,
    status_object,
)
from .tool_map import TOOL_COUNT, full_tool_map, slot_mismatch, validate_tool_map

SNAPMAKER_U1_VARIANT = "snapmaker_u1"
SNAPMAKER_U1_CAPABILITIES = replace(
    MOONRAKER_CAPABILITIES,
    requires_ready_before_send=True,
    support_level="beta",
)
_EXTRA_EXTRUDERS = ("extruder1", "extruder2", "extruder3")
U1_OBJECTS: dict[str, list[str] | None] = {
    **SUBSCRIPTIONS,
    "print_stats": [*(SUBSCRIPTIONS["print_stats"] or []), "info"],
    **dict.fromkeys(_EXTRA_EXTRUDERS),
    "print_task_config": None,
    "pause_resume": None,
    "display_status": None,
}
_UNKNOWN_COLOR = "#9CA3AF"
_DEFINITE_REJECTIONS = frozenset({400, 404, 409})
_STARTED_STATES = frozenset({"printing", "paused", "complete", "cancelled", "error"})
_RESETTABLE_STATES = IDLE_PRINT_STATES | {"error"}
_LIVE_STATES = frozenset({"printing", "paused"})


class _StartRejected(MoonrakerHTTPError):
    """A 2xx answer or a foreign print that means the start definitely failed."""

    code = "provider_command_rejected"


def start_rejection(receipt: object) -> str | None:
    """The printer's message when ``receipt`` is the U1's 200 error answer."""

    result = receipt.get("result") if isinstance(receipt, Mapping) else None
    if isinstance(result, Mapping) and result.get("state") == "error":
        return str(result.get("message") or "print start rejected")
    return None


def _rejected(message: str) -> _StartRejected:
    return _StartRejected(
        f"print start rejected: {message}", status=200, body_excerpt=message[:200]
    )


def foreign_print(status: Mapping[str, Any], remote_filename: str) -> bool:
    """True when a started state names a file other than ``remote_filename``."""

    stats = status_object(status, "print_stats")
    if print_state(status) not in _STARTED_STATES:
        return False
    filename = stats.get("filename")
    return bool(filename) and filename != remote_filename


def _material_tools() -> list[dict[str, str]]:
    return [
        {"tool_key": f"tool{i}", "label": f"Tool {i + 1}"} for i in range(TOOL_COUNT)
    ]


def _entry(config: Mapping[str, Any], key: str, index: int) -> Any:
    values = config.get(key)
    if isinstance(values, (list, tuple)) and index < len(values):
        return values[index]
    return None


def _material_slots(config: Mapping[str, Any]) -> list[dict[str, Any]]:
    exists = config.get("filament_exist")
    slots = []
    for index in range(TOOL_COUNT):
        color = _entry(config, "filament_color_rgba", index) or _entry(
            config, "filament_color", index
        )
        loaded = not isinstance(exists, (list, tuple)) or _entry(
            config, "filament_exist", index
        )
        material = _entry(config, "filament_type", index)
        brand = _entry(config, "filament_vendor", index)
        slots.append(
            {
                "slot_key": f"tool{index}",
                "label": f"Tool {index + 1}",
                "tool_key": f"tool{index}",
                "state": "loaded" if loaded else "empty",
                "material_type": str(material) if material else None,
                "material_brand": str(brand) if brand else None,
                "color_hex": "#" + str(color)[:6].upper() if color else _UNKNOWN_COLOR,
            }
        )
    return slots


def _normalize(
    delta: Mapping[str, Any], current: Mapping[str, Mapping[str, Any]]
) -> dict[str, Any]:
    """Add the product's neutral fields to a status frame.

    ``current`` holds every raw object seen so far, because a WebSocket frame
    carries only what changed.
    """

    out = dict(delta)
    if "print_stats" in delta or "pause_resume" in delta:
        stats = current.get("print_stats", {})
        merged = dict(delta.get("print_stats") or {})
        state = (
            "paused"
            if current.get("pause_resume", {}).get("is_paused") is True
            else stats.get("state")
        )
        if state is not None:
            merged["state"] = state
        info = stats.get("info")
        if isinstance(info, Mapping):
            merged["external_current_layer"] = info.get("current_layer")
            merged["external_total_layers"] = info.get("total_layer")
        out["print_stats"] = merged
    if "display_status" in delta or "virtual_sdcard" in delta:
        progress = current.get("display_status", {}).get("progress")
        if progress is not None:
            out["virtual_sdcard"] = {
                **(delta.get("virtual_sdcard") or {}),
                "progress": progress,
            }
    if "print_task_config" in delta:
        out["material_slots"] = _material_slots(current["print_task_config"])
        out["material_tools"] = _material_tools()
    return out


class SnapmakerU1Client(MoonrakerClient):
    """Four toolheads, and a tool-mapped start that fails closed."""

    capabilities = SNAPMAKER_U1_CAPABILITIES
    subscription_objects = U1_OBJECTS
    upload_inactivity_timeout = 60.0
    upload_deadline_base = 120.0
    upload_deadline_per_mib = 4.0
    upload_deadline_cap = 1800.0
    start_poll_interval = 0.5
    start_poll_timeout = 10.0

    # -- status -------------------------------------------------------------

    async def query_status(self) -> dict[str, Any]:
        response = await self._query_objects(U1_OBJECTS)
        result = response.get("result")
        status = result.get("status") if isinstance(result, Mapping) else None
        if not isinstance(result, Mapping) or not isinstance(status, Mapping):
            raise MoonrakerError("invalid Moonraker status")
        normalized = _normalize(status, status)
        normalized.setdefault("material_slots", [])
        normalized.setdefault("material_tools", _material_tools())
        return {**response, "result": {**result, "status": normalized}}

    def _active_spool_update(self, spool_id: object) -> None:
        return None

    async def subscribe(
        self,
        on_status: Callable[[dict[str, Any]], Awaitable[None]],
        *,
        stop_event: asyncio.Event | None = None,
        reconnect: bool = True,
    ) -> None:
        current: dict[str, dict[str, Any]] = {}

        async def normalized(delta: dict[str, Any]) -> None:
            for name, fields in delta.items():
                if isinstance(fields, Mapping):
                    current.setdefault(name, {}).update(fields)
            await on_status(_normalize(delta, current))

        await super().subscribe(normalized, stop_event=stop_event, reconnect=reconnect)

    def status_ready(self, status: Mapping[str, Any]) -> bool:
        return (
            print_state(status) in IDLE_PRINT_STATES
            and status_object(status, "webhooks").get("state") == "ready"
            and status_object(status, "pause_resume").get("is_paused") is False
            and status_object(status, "idle_timeout").get("state") != "Printing"
        )

    # -- upload -------------------------------------------------------------

    async def upload_gcode(
        self,
        local_path: Path,
        remote_filename: str,
        *,
        start_print: bool = False,
    ) -> dict[str, Any]:
        size_mib = local_path.stat().st_size / (1024 * 1024)
        deadline = min(
            self.upload_deadline_cap,
            self.upload_deadline_base + self.upload_deadline_per_mib * size_mib,
        )
        data = {"root": "gcodes", "print": "true" if start_print else "false"}
        with local_path.open("rb") as handle:
            files = {"file": (remote_filename, handle, "application/octet-stream")}
            try:
                async with asyncio.timeout(deadline):
                    response = await self._http_client.post(
                        f"{self.base_url}/server/files/upload",
                        headers=self._headers(),
                        data=data,
                        files=files,
                        timeout=httpx.Timeout(self.upload_inactivity_timeout),
                    )
            except (httpx.HTTPError, TimeoutError) as exc:
                await self._discard_partial(remote_filename)
                raise MoonrakerError(
                    f"upload transport error: {type(exc).__name__}"
                ) from exc
        if not 200 <= response.status_code < 300:
            raise MoonrakerHTTPError(
                f"upload failed {response.status_code}: {response.text[:200]}",
                status=response.status_code,
                body_excerpt=response.text[:200],
            )
        return response.json()

    async def _discard_partial(self, remote_filename: str) -> None:
        try:
            await self.delete_gcode_file(remote_filename)
        except MoonrakerError as exc:
            self._logger.warning("partial upload not deleted: %s", exc)

    # -- start --------------------------------------------------------------

    def _reject_start_receipt(self, receipt: dict[str, Any]) -> None:
        message = start_rejection(receipt)
        if message is not None:
            raise _rejected(message)

    # -- tool-mapped start --------------------------------------------------

    async def start_with_tool_map(
        self,
        remote_filename: str,
        tool_map: Sequence[int],
        *,
        filament_types: Sequence[str | None] | None = None,
        still_wanted: Callable[[], Awaitable[bool]] | None = None,
        before_start: Callable[[], Awaitable[object]] | None = None,
    ) -> dict[str, Any]:
        """Check, map, verify, re-check and start under one command lock.

        The lock is process-local; other Moonraker clients are not excluded.
        Only private unlocked helpers may be called while it is held.
        """

        mapping = validate_tool_map(tool_map)
        full = full_tool_map(mapping)
        async with self._command_lock():
            status = await self._preflight_status_unlocked()
            await self._require_wanted(still_wanted)
            self._require_sendable(status, mapping, filament_types)
            try:
                await self._set_map_unlocked(full)
                await self._verify_map_unlocked(full)
                self._require_sendable(
                    await self._preflight_status_unlocked(), mapping, filament_types
                )
                await self._require_wanted(still_wanted)
                if before_start is not None:
                    await before_start()
            except Exception:
                await self._reset_unlocked()
                raise
            try:
                receipt = await self._request(
                    "POST",
                    "/printer/print/start",
                    params={"filename": remote_filename},
                )
            except MoonrakerHTTPError as exc:
                # Any other failure leaves the print possibly running: no reset.
                if exc.status in _DEFINITE_REJECTIONS:
                    await self._reset_unlocked()
                raise
            message = start_rejection(receipt)
            if message is not None:
                await self._reset_unlocked()
                raise _rejected(message)
            try:
                await self._await_started_unlocked(remote_filename)
            except _StartRejected:
                await self._reset_unlocked()
                raise
            return receipt

    async def reset_tool_map(self) -> None:
        try:
            async with self._command_lock():
                await self._reset_unlocked()
        except Exception:
            self._logger.exception("tool map reset failed")

    async def _status_unlocked(self) -> dict[str, Any]:
        return await self.query_status()

    async def _preflight_status_unlocked(self) -> dict[str, Any]:
        try:
            return await self._status_unlocked()
        except MoonrakerError as exc:
            raise ToolMapSequenceError(str(exc), code="printer_not_ready") from exc

    def _require_sendable(
        self,
        status: Mapping[str, Any],
        tool_map: Sequence[int],
        filament_types: Sequence[str | None] | None,
    ) -> None:
        if not printer_status_ready(self, status):
            raise ToolMapSequenceError(code="printer_not_ready")
        slots = status["result"]["status"].get("material_slots")
        if slot_mismatch(slots, tool_map, filament_types):
            raise ToolMapSequenceError(code="printer_slot_mismatch")

    @staticmethod
    async def _require_wanted(
        still_wanted: Callable[[], Awaitable[bool]] | None,
    ) -> None:
        if still_wanted is not None and not await still_wanted():
            raise ToolMapSequenceError(code="job_not_uploading")

    async def _write_map_entry(self, logical: int, physical: int) -> None:
        await self._send_gcode(
            "SET_PRINT_EXTRUDER_MAP CONFIG_EXTRUDER=%d MAP_EXTRUDER=%d"
            % (logical, physical)
        )

    async def _set_map_unlocked(self, full: Sequence[int]) -> None:
        for logical, physical in enumerate(full):
            try:
                await self._write_map_entry(logical, physical)
            except MoonrakerError as exc:
                raise ToolMapSequenceError(
                    str(exc), code="printer_map_rejected"
                ) from exc

    async def _verify_map_unlocked(self, full: Sequence[int]) -> None:
        try:
            response = await self._query_objects(
                {"print_task_config": ["extruder_map_table"]}
            )
        except MoonrakerError as exc:
            raise ToolMapSequenceError(
                str(exc), code="printer_map_verify_failed"
            ) from exc
        table = status_object(response, "print_task_config").get("extruder_map_table")
        # The firmware table has 32 entries (4 used here); compare only ours.
        if not isinstance(table, list) or len(table) < len(full) or table[: len(full)] != list(full):
            raise ToolMapSequenceError(code="printer_map_verify_failed")

    async def _reset_unlocked(self) -> None:
        """Write the identity map unless a print is running. Never raises."""

        try:
            if print_state(await self._status_unlocked()) not in _RESETTABLE_STATES:
                return
        except Exception as exc:  # noqa: BLE001 - the original failure wins
            self._logger.warning("tool map not reset, status unreadable: %s", exc)
            return
        for tool in range(TOOL_COUNT):
            try:
                await self._write_map_entry(tool, tool)
            except Exception as exc:  # noqa: BLE001 - try every entry
                self._logger.warning("tool map reset entry %d failed: %s", tool, exc)

    async def _await_started_unlocked(self, remote_filename: str) -> None:
        # Firmware may report standby briefly; releasing the lock then would let
        # a second sender rewrite the map under the running print. A finished
        # state can still name the previous print, so it is only foreign if it
        # stays that way until the deadline.
        foreign = False
        try:
            async with asyncio.timeout(self.start_poll_timeout):
                while True:
                    try:
                        status = await self._status_unlocked()
                    except MoonrakerError:
                        status = {}
                    state = print_state(status)
                    if state:
                        foreign = foreign_print(status, remote_filename)
                    if state in _STARTED_STATES and not foreign:
                        if not status_object(status, "print_stats").get("filename"):
                            self._logger.warning(
                                "print state has no filename; ownership unchecked"
                            )
                        return
                    if state in _LIVE_STATES and foreign:
                        break
                    await asyncio.sleep(self.start_poll_interval)
        except TimeoutError:
            if not foreign:
                self._logger.warning("print accepted but not yet reported as printing")
                return
        raise _rejected("another file is loaded on the printer")
