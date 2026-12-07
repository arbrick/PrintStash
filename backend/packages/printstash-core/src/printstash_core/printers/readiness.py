"""The one rule for whether a printer may be sent a new print."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

IDLE_PRINT_STATES = frozenset({"standby", "ready", "idle", "complete", "cancelled", "error"})


def status_object(status: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    """One object of a ``result.status`` envelope, empty when absent."""

    value: object = status
    for key in ("result", "status", name):
        value = value.get(key) if isinstance(value, Mapping) else None
    return value if isinstance(value, Mapping) else {}


def print_state(status: Mapping[str, Any]) -> str:
    return str(status_object(status, "print_stats").get("state", "")).lower()


def printer_status_ready(provider: object, status: Mapping[str, Any]) -> bool:
    """A provider's own ``status_ready`` replaces the generic idle rule."""

    # A declared method, never an attribute a proxy or stand-in makes up.
    check = getattr(type(provider), "status_ready", None)
    if check is not None:
        return bool(check(provider, status))
    return print_state(status) in IDLE_PRINT_STATES
