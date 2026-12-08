"""Tool-mapped print jobs: their stored inputs and crash recovery."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass
from datetime import timedelta

from printstash_core.printers import (
    ProviderError,
    ToolMapClient,
    ToolMapSequenceError,
)
from printstash_core.printers.readiness import (
    IDLE_PRINT_STATES,
    print_state,
    status_object,
)
from printstash_core.printers.tool_map import validate_tool_map
from sqlalchemy import update
from sqlmodel import Session, col, select

from app.core.errors import ErrorKind, OperationError
from app.core.logging import get_logger
from app.core.time import ensure_utc, utcnow
from app.db.models import (
    ArtifactMaterialRequirement,
    Printer,
    PrintJob,
    PrintJobState,
)
from app.db.scopes import live
from app.db.session import get_session_factory

logger = get_logger(__name__)

# Longer than the upload deadline cap, so a live upload is never "stranded".
RECOVERY_AGE_GUARD = timedelta(minutes=35)
RECOVERY_UNREACHABLE_LIMIT = timedelta(hours=24)
RECOVERY_INTERVAL_SECONDS = 600.0


def job_tool_map(job: PrintJob) -> list[int] | None:
    return job.tool_map


def filament_types(session: Session, file_id: int) -> list[str | None] | None:
    """Material type per logical filament, or ``None`` when the G-code says nothing."""

    rows = session.exec(
        select(ArtifactMaterialRequirement).where(
            ArtifactMaterialRequirement.file_id == file_id
        )
    ).all()
    if not rows:
        return None
    by_index = {row.tool_index: row.material_type for row in rows}
    return [by_index.get(index) for index in range(max(by_index) + 1)]


def require_valid_shape(tool_map: object, filament_count: int | None = None) -> None:
    try:
        validate_tool_map(tool_map, filament_count=filament_count)
    except ToolMapSequenceError as exc:
        raise OperationError(exc.code, kind=ErrorKind.UNPROCESSABLE) from exc


def require_valid_request(
    session: Session, provider: object, tool_map: object, file_id: int
) -> list[str | None] | None:
    """API-time rules for a requested map; returns the G-code's filament types."""

    require_valid_shape(tool_map)
    if not isinstance(provider, ToolMapClient):
        raise OperationError("tool_map_unsupported", kind=ErrorKind.CONFLICT)
    wanted = filament_types(session, file_id)
    require_valid_shape(tool_map, None if wanted is None else len(wanted))
    return wanted


def still_uploading(job_id: int) -> Callable[[], Awaitable[bool]]:
    def read() -> bool:
        with get_session_factory().scoped_session() as session:
            job = session.get(PrintJob, job_id)
            return job is not None and job.state == PrintJobState.UPLOADING

    async def check() -> bool:
        return await asyncio.to_thread(read)

    return check


@dataclass(frozen=True)
class _Stranded:
    job_id: int
    printer: Printer | None
    remote_filename: str
    state: PrintJobState
    age: timedelta


def stranded_claims() -> set[int]:
    """Tool-mapped claims the dispatcher's stranded sweep is about to fail."""

    with get_session_factory().scoped_session() as session:
        rows = session.exec(
            select(PrintJob).where(
                PrintJob.state == PrintJobState.UPLOADING,
                col(PrintJob.dispatch_claimed_at).is_not(None),
                live(PrintJob),
            )
        ).all()
        return {int(row.id) for row in rows if job_tool_map(row) is not None}


def _candidates(job_ids: Collection[int] | None) -> list[_Stranded]:
    now = ensure_utc(utcnow())
    with get_session_factory().scoped_session() as session:
        statement = select(PrintJob).where(live(PrintJob))
        if job_ids is None:
            statement = statement.where(PrintJob.state == PrintJobState.UPLOADING)
        else:
            statement = statement.where(col(PrintJob.id).in_(job_ids))
        found = []
        for row in session.exec(statement).all():
            age = now - ensure_utc(row.updated_at)
            if job_tool_map(row) is None or (
                job_ids is None and age < RECOVERY_AGE_GUARD
            ):
                continue
            printer = (
                session.get(Printer, row.printer_id)
                if row.printer_id is not None
                else None
            )
            if printer is not None:
                session.expunge(printer)
            found.append(
                _Stranded(int(row.id), printer, row.remote_filename, row.state, age)
            )
        return found


def _settle(job: _Stranded, state: PrintJobState, error: str | None) -> None:
    now = utcnow()
    values: dict[str, object] = {
        "state": state,
        "error": error,
        "retryable": error == "provider_interrupted",
        "updated_at": now,
    }
    if state == PrintJobState.STARTED:
        values.update(started_at=now, finished_at=None)
    else:
        values.update(finished_at=now, production_cost=None)
    with get_session_factory().scoped_session() as session:
        session.exec(
            update(PrintJob)
            .where(col(PrintJob.id) == job.job_id, col(PrintJob.state) == job.state)
            .values(**values)
        )
        session.commit()


async def _recover(job: _Stranded, provider_builder) -> None:
    try:
        if job.printer is None:
            raise ProviderError("printer_not_found")
        provider = provider_builder(job.printer)
        status = await provider.query_status()
        state = print_state(status)
        if not state:
            raise ProviderError("printer_status_unknown")
    except Exception as exc:  # noqa: BLE001 - one printer must not stop the pass
        logger.warning("tool map recovery skipped job=%s: %s", job.job_id, exc)
        if (
            job.state == PrintJobState.UPLOADING
            and job.age > RECOVERY_UNREACHABLE_LIMIT
        ):
            _settle(job, PrintJobState.FAILED, "dispatch_outcome_unknown")
        return
    if state in {"printing", "paused"}:
        filename = status_object(status, "print_stats").get("filename")
        if filename == job.remote_filename:
            _settle(job, PrintJobState.STARTED, None)
        elif job.state == PrintJobState.UPLOADING:
            _settle(job, PrintJobState.FAILED, "dispatch_outcome_unknown")
        return
    if state not in IDLE_PRINT_STATES | {"error"}:
        return
    if isinstance(provider, ToolMapClient):
        await provider.reset_tool_map()
    if job.state == PrintJobState.UPLOADING:
        _settle(job, PrintJobState.FAILED, "provider_interrupted")


async def recover_tool_maps(
    provider_builder, *, job_ids: Collection[int] | None = None
) -> None:
    """Settle tool-mapped jobs a dead sender left behind, restoring idle maps.

    ``job_ids`` names claims already known to be stranded, which skips the age
    guard that otherwise protects a live upload.
    """

    if job_ids is not None and not job_ids:
        return
    for job in await asyncio.to_thread(_candidates, job_ids):
        await _recover(job, provider_builder)


async def _run_recovery(provider_builder) -> None:
    while True:
        try:
            await recover_tool_maps(provider_builder)
        except Exception:
            logger.exception("tool map recovery pass failed")
        await asyncio.sleep(RECOVERY_INTERVAL_SECONDS)


def start_tool_map_recovery(provider_builder) -> asyncio.Task[None]:
    return asyncio.create_task(
        _run_recovery(provider_builder), name="tool-map-recovery"
    )
