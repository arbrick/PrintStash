"""Pure rules for a logical-filament to physical-tool map."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from .models import ToolMapSequenceError

TOOL_COUNT = 4


def validate_tool_map(
    tool_map: object, *, filament_count: int | None = None
) -> list[int]:
    # ``type(v) is int``: the queued path reads JSON, where bools and floats hide.
    if (
        not isinstance(tool_map, (list, tuple))
        or not 1 <= len(tool_map) <= TOOL_COUNT
        or any(type(v) is not int or not 0 <= v < TOOL_COUNT for v in tool_map)
        or len(set(tool_map)) != len(tool_map)
        or (filament_count is not None and len(tool_map) != filament_count)
    ):
        raise ToolMapSequenceError(code="tool_map_invalid")
    return list(tool_map)


def full_tool_map(tool_map: Sequence[int]) -> list[int]:
    """All four entries, so no stale one survives: unused tools fill ascending."""

    unused = [tool for tool in range(TOOL_COUNT) if tool not in tool_map]
    return [*tool_map, *unused]


def _material(value: object) -> str:
    return str(value or "").strip().casefold()


def slot_mismatch(
    material_slots: object,
    tool_map: Sequence[int],
    filament_types: Sequence[str | None] | None = None,
) -> bool:
    """Whether a mapped slot is not loaded, or holds a different material type.

    Pass ``filament_types=None`` when the compatibility policy allows a type
    difference; a mapped slot must be loaded either way.
    """

    slots = {
        slot.get("slot_key"): slot
        for slot in (material_slots if isinstance(material_slots, list) else [])
        if isinstance(slot, Mapping)
    }
    for index, tool in enumerate(tool_map):
        slot = slots.get(f"tool{tool}")
        if slot is None or slot.get("state") != "loaded":
            return True
        wanted = _material(
            filament_types[index]
            if filament_types is not None and index < len(filament_types)
            else None
        )
        loaded = _material(slot.get("material_type"))
        if wanted and loaded and wanted != loaded:
            return True
    return False
