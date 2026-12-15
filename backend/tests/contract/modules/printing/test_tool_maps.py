"""Tool-mapped jobs end to end: send seam, queue, recovery and post-print reset.

The printer is the mock U1 on a real socket. The stored map is supplied through
``tool_maps.job_tool_map``, the one place a job's map is read.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from printstash_core.printers import ProviderError, ToolMapSequenceError
from sqlmodel import Session

from app.core.config import _overlay
from app.core.time import utcnow
from app.db.models import (
    ArtifactMaterialRequirement,
    CompatibilityPolicy,
    File,
    Printer,
    PrintJob,
    PrintJobState,
    RoutingStrategy,
)
from app.modules.printing import fleet, printer_jobs, tool_maps
from app.modules.printing.printer_hub import PrinterHub
from app.modules.printing.printer_provider import (
    build_provider_registry,
    get_provider_client,
)
from tests.factories import (
    a_gcode_artifact,
    build_print_job,
    build_printer,
    build_user,
)
from tests.fakes.snapmaker_u1 import IDENTITY, MockU1, map_lines, running_u1

REMOTE = "part.gcode"
OTHER = "other.gcode"
START = "POST /printer/print/start"
PERMUTED = [2, 0, 1, 3]


@pytest.fixture(autouse=True)
def _use_threaded_db(threaded_hub_db: None) -> None:
    """Dispatch and the hub write from worker threads."""


@pytest.fixture
def u1() -> Iterator[MockU1]:
    with running_u1() as mock:
        yield mock


@pytest.fixture
def stored_maps(monkeypatch: pytest.MonkeyPatch) -> dict[int, list]:
    maps: dict[int, list] = {}
    monkeypatch.setattr(tool_maps, "job_tool_map", lambda job: maps.get(job.id))
    return maps


class _Backend:
    def __init__(self, path: Path) -> None:
        self.path = path

    def exists(self, _key: str) -> bool:
        return True

    @contextmanager
    def local_path(self, _key: str):
        yield self.path


@pytest.fixture
def backend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Backend:
    gcode = tmp_path / REMOTE
    gcode.write_text("G28\nG1 X1 Y1\n")
    stored = _Backend(gcode)
    monkeypatch.setattr(printer_jobs, "get_backend", lambda: stored)
    return stored


def _build_provider(printer: Printer):
    return get_provider_client(printer, registry=build_provider_registry())


def _printer(
    session: Session, url: str, variant: str | None = "snapmaker_u1"
) -> Printer:
    return build_printer(session, moonraker_url=url, provider_variant=variant)


def _job(
    session: Session,
    printer: Printer,
    artifact: File,
    state: PrintJobState = PrintJobState.QUEUED,
    **overrides,
) -> PrintJob:
    return build_print_job(
        session,
        artifact,
        printer=printer,
        state=state,
        remote_filename=REMOTE,
        **overrides,
    )


def _needs(session: Session, artifact: File, *materials: str) -> None:
    for index, material in enumerate(materials):
        session.add(
            ArtifactMaterialRequirement(
                file_id=artifact.id, tool_index=index, material_type=material
            )
        )
    session.commit()


def _reload(session: Session, job: PrintJob) -> PrintJob:
    session.expire_all()
    return session.get(PrintJob, job.id)


def _transfer(backend, provider, artifact, **kwargs):
    kwargs.setdefault("start_print", True)
    kwargs.setdefault("tool_map", [2, 0])
    return asyncio.run(
        printer_jobs.transfer_artifact(backend, provider, artifact, REMOTE, **kwargs)
    )


def _dispatch(job: PrintJob) -> None:
    assert asyncio.run(printer_jobs.dispatch_next(_build_provider)) == job.id


class TestTransferArtifact:
    def test_a_generic_provider_refuses_a_map_before_uploading(
        self, db_session: Session, u1: MockU1, backend: _Backend
    ) -> None:
        provider = _build_provider(_printer(db_session, u1.base_url, "generic"))

        with pytest.raises(ToolMapSequenceError) as raised:
            _transfer(backend, provider, a_gcode_artifact(db_session))

        assert raised.value.code == "tool_map_unsupported"
        assert u1.log() == []

    def test_upload_only_writes_no_map(
        self, db_session: Session, u1: MockU1, backend: _Backend
    ) -> None:
        provider = _build_provider(_printer(db_session, u1.base_url))

        _transfer(backend, provider, a_gcode_artifact(db_session), start_print=False)

        assert u1.writes() == []
        assert START not in u1.events()

    def test_a_sequence_error_keeps_its_code_when_outcome_marking_is_on(
        self, db_session: Session, u1: MockU1, backend: _Backend
    ) -> None:
        provider = _build_provider(_printer(db_session, u1.base_url))
        u1.fault(reject_map=True)

        with pytest.raises(ToolMapSequenceError) as raised:
            _transfer(
                backend,
                provider,
                a_gcode_artifact(db_session),
                mark_outcome_unknown=True,
            )

        assert raised.value.code == "printer_map_rejected"

    @pytest.mark.parametrize("fault", ["start_500", "drop_start_response"])
    def test_an_unknown_start_is_marked_outcome_unknown(
        self, db_session: Session, u1: MockU1, backend: _Backend, fault: str
    ) -> None:
        provider = _build_provider(_printer(db_session, u1.base_url))
        u1.fault(**{fault: True})

        with pytest.raises(printer_jobs.DispatchOutcomeUnknownError):
            _transfer(
                backend,
                provider,
                a_gcode_artifact(db_session),
                mark_outcome_unknown=True,
            )

        assert u1.events()[-1] == START

    def test_an_upload_failure_is_not_marked_outcome_unknown(
        self, db_session: Session, u1: MockU1, backend: _Backend
    ) -> None:
        provider = _build_provider(_printer(db_session, u1.base_url))
        u1.fault(reject_upload=True)

        with pytest.raises(ProviderError) as raised:
            _transfer(
                backend,
                provider,
                a_gcode_artifact(db_session),
                mark_outcome_unknown=True,
            )

        assert raised.value.code == "provider_transport_error"
        assert u1.writes() == []


class TestQueuedDispatch:
    def test_a_mapped_job_starts_with_its_map(
        self,
        db_session: Session,
        u1: MockU1,
        backend: _Backend,
        stored_maps: dict,
    ) -> None:
        job = _job(
            db_session,
            _printer(db_session, u1.base_url),
            a_gcode_artifact(db_session),
        )
        stored_maps[job.id] = [2, 0]

        _dispatch(job)

        assert _reload(db_session, job).state == PrintJobState.STARTED
        assert u1.map() == PERMUTED

    def test_a_job_without_a_map_writes_none(
        self,
        db_session: Session,
        u1: MockU1,
        backend: _Backend,
        stored_maps: dict,
    ) -> None:
        job = _job(
            db_session,
            _printer(db_session, u1.base_url),
            a_gcode_artifact(db_session),
        )

        _dispatch(job)

        assert _reload(db_session, job).state == PrintJobState.STARTED
        assert u1.writes() == []

    def test_an_unmapped_job_refused_by_a_busy_printer_fails_like_a_refused_start(
        self,
        db_session: Session,
        u1: MockU1,
        backend: _Backend,
        stored_maps: dict,
    ) -> None:
        job = _job(
            db_session,
            _printer(db_session, u1.base_url),
            a_gcode_artifact(db_session),
        )
        u1.fault(busy_at_start=True)

        _dispatch(job)

        stored = _reload(db_session, job)
        # Klipper refuses a second start while printing, so an unmapped start the
        # printer answered is a plain failure (only a mapped start is fenced as
        # outcome unknown); no map is written for an unmapped job.
        assert (stored.state, stored.error) == (
            PrintJobState.FAILED,
            "provider_transport_error",
        )
        assert u1.writes() == []

    @pytest.mark.parametrize(
        ("setup", "code"),
        [
            ({"faults": {"empty_slot_after_upload": 2}}, "printer_slot_mismatch"),
            ({"faults": {"busy_after_upload": True}}, "printer_not_ready"),
            ({"faults": {"reject_map": True}}, "printer_map_rejected"),
            ({"faults": {"ignore_map": True}}, "printer_map_verify_failed"),
            ({"faults": {"reject_start": True}}, "dispatch_outcome_unknown"),
            ({"faults": {"start_500": True}}, "dispatch_outcome_unknown"),
            ({"faults": {"busy_at_start": True}}, "dispatch_outcome_unknown"),
            ({"faults": {"other_client_at_start": True}}, "dispatch_outcome_unknown"),
            ({"faults": {"reject_upload": True}}, "provider_transport_error"),
            ({"idle_timeout_state": "Printing"}, "printer_not_ready"),
            (
                {"filament": {"exist": [True, True, False, True]}},
                "printer_slot_mismatch",
            ),
        ],
    )
    def test_persists_the_failure_code_verbatim(
        self,
        db_session: Session,
        u1: MockU1,
        backend: _Backend,
        stored_maps: dict,
        setup: dict,
        code: str,
    ) -> None:
        job = _job(
            db_session,
            _printer(db_session, u1.base_url),
            a_gcode_artifact(db_session),
        )
        stored_maps[job.id] = [2, 0]
        u1.patch(**setup)

        _dispatch(job)

        stored = _reload(db_session, job)
        assert (stored.state, stored.error) == (PrintJobState.FAILED, code)

    def test_a_rejected_start_still_resets_the_map(
        self,
        db_session: Session,
        u1: MockU1,
        backend: _Backend,
        stored_maps: dict,
    ) -> None:
        job = _job(
            db_session,
            _printer(db_session, u1.base_url),
            a_gcode_artifact(db_session),
        )
        stored_maps[job.id] = [2, 0]
        u1.fault(reject_start=True)

        _dispatch(job)

        assert u1.map() == IDENTITY

    @pytest.mark.parametrize(
        ("tool_map", "strategy"),
        [
            ([1, 1], RoutingStrategy.MANUAL),
            ([0], RoutingStrategy.MANUAL),
            ([0, 1], RoutingStrategy.LEAST_BUSY),
        ],
    )
    def test_revalidates_the_map_before_uploading(
        self,
        db_session: Session,
        u1: MockU1,
        backend: _Backend,
        stored_maps: dict,
        tool_map: list,
        strategy: RoutingStrategy,
    ) -> None:
        artifact = a_gcode_artifact(db_session)
        _needs(db_session, artifact, "PLA", "PLA")
        job = _job(
            db_session,
            _printer(db_session, u1.base_url),
            artifact,
            routing_strategy=strategy,
        )
        stored_maps[job.id] = tool_map

        _dispatch(job)

        assert _reload(db_session, job).error == "tool_map_invalid"
        assert u1.log() == []

    def test_a_retried_job_on_a_now_generic_printer_is_unsupported(
        self,
        db_session: Session,
        u1: MockU1,
        backend: _Backend,
        stored_maps: dict,
    ) -> None:
        printer = _printer(db_session, u1.base_url)
        job = _job(
            db_session,
            printer,
            a_gcode_artifact(db_session),
            PrintJobState.FAILED,
            retryable=True,
        )
        stored_maps[job.id] = [2, 0]
        printer.provider_variant = "generic"
        db_session.add(printer)
        db_session.commit()
        fleet.retry_queue_job(db_session, job.id, build_user(db_session))

        _dispatch(job)

        assert _reload(db_session, job).error == "tool_map_unsupported"
        assert u1.log() == []

    @pytest.mark.parametrize(
        ("policy", "state", "error"),
        [
            (CompatibilityPolicy.SAFE, PrintJobState.FAILED, "printer_slot_mismatch"),
            (CompatibilityPolicy.ALLOW_MISMATCH, PrintJobState.STARTED, None),
        ],
    )
    def test_a_type_difference_fails_only_under_the_safe_policy(
        self,
        db_session: Session,
        u1: MockU1,
        backend: _Backend,
        stored_maps: dict,
        policy: CompatibilityPolicy,
        state: PrintJobState,
        error: str | None,
    ) -> None:
        artifact = a_gcode_artifact(db_session)
        _needs(db_session, artifact, "PLA")
        job = _job(
            db_session,
            _printer(db_session, u1.base_url),
            artifact,
            compatibility_policy=policy,
        )
        stored_maps[job.id] = [3]

        _dispatch(job)

        stored = _reload(db_session, job)
        assert (stored.state, stored.error) == (state, error)

    def test_a_job_cancelled_during_the_upload_stays_cancelled(
        self,
        db_session: Session,
        u1: MockU1,
        backend: _Backend,
        stored_maps: dict,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        job = _job(
            db_session,
            _printer(db_session, u1.base_url),
            a_gcode_artifact(db_session),
        )
        stored_maps[job.id] = [2, 0]
        job_id = job.id

        def cancelled_while_uploading(printer: Printer):
            provider = _build_provider(printer)
            upload = provider.upload

            async def then_cancel(local: Path, remote: str):
                receipt = await upload(local, remote)
                row = db_session.get(PrintJob, job_id)
                row.state = PrintJobState.CANCELLED
                db_session.add(row)
                db_session.commit()
                return receipt

            provider.upload = then_cancel
            return provider

        asyncio.run(printer_jobs.dispatch_next(cancelled_while_uploading))

        stored = _reload(db_session, job)
        assert (stored.state, stored.error) == (PrintJobState.CANCELLED, None)
        assert u1.writes() == []
        assert START not in u1.events()


def _stranded(
    session: Session,
    printer: Printer,
    maps: dict,
    *,
    age: timedelta = timedelta(hours=1),
    claimed: bool = False,
) -> PrintJob:
    job = _job(
        session,
        printer,
        a_gcode_artifact(session),
        PrintJobState.UPLOADING,
        updated_at=utcnow() - age,
        dispatch_claimed_at=utcnow() - age if claimed else None,
    )
    maps[job.id] = [2, 0]
    return job


def _recover(**kwargs) -> None:
    asyncio.run(tool_maps.recover_tool_maps(_build_provider, **kwargs))


class TestRecovery:
    @pytest.mark.parametrize("claimed", [True, False])
    def test_an_idle_printer_has_its_interrupted_job_settled(
        self, db_session: Session, u1: MockU1, stored_maps: dict, claimed: bool
    ) -> None:
        job = _stranded(
            db_session,
            _printer(db_session, u1.base_url),
            stored_maps,
            claimed=claimed,
        )
        u1.dirty_map(PERMUTED)

        _recover()

        stored = _reload(db_session, job)
        assert (stored.state, stored.error, stored.retryable) == (
            PrintJobState.FAILED,
            "provider_interrupted",
            True,
        )
        assert u1.map() == IDENTITY

    @pytest.mark.parametrize(
        ("printing", "state", "error"),
        [
            (REMOTE, PrintJobState.STARTED, None),
            (OTHER, PrintJobState.FAILED, "dispatch_outcome_unknown"),
        ],
    )
    def test_a_running_print_is_never_written_to(
        self,
        db_session: Session,
        u1: MockU1,
        stored_maps: dict,
        printing: str,
        state: PrintJobState,
        error: str | None,
    ) -> None:
        job = _stranded(db_session, _printer(db_session, u1.base_url), stored_maps)
        u1.print_file(printing)

        _recover()

        stored = _reload(db_session, job)
        assert (stored.state, stored.error) == (state, error)
        assert u1.writes() == []

    def test_a_young_upload_is_left_alone(
        self, db_session: Session, u1: MockU1, stored_maps: dict
    ) -> None:
        job = _stranded(
            db_session,
            _printer(db_session, u1.base_url),
            stored_maps,
            age=timedelta(minutes=34),
        )

        _recover()

        assert _reload(db_session, job).state == PrintJobState.UPLOADING
        assert u1.log() == []

    @pytest.mark.parametrize(
        ("age", "state", "error"),
        [
            (timedelta(hours=1), PrintJobState.UPLOADING, None),
            (timedelta(hours=25), PrintJobState.FAILED, "dispatch_outcome_unknown"),
        ],
    )
    def test_an_unreachable_printer_is_skipped_for_a_day(
        self,
        db_session: Session,
        stored_maps: dict,
        age: timedelta,
        state: PrintJobState,
        error: str | None,
    ) -> None:
        job = _stranded(
            db_session,
            _printer(db_session, "http://127.0.0.1:1"),
            stored_maps,
            age=age,
        )

        _recover()

        stored = _reload(db_session, job)
        assert (stored.state, stored.error) == (state, error)

    def test_a_claim_already_failed_by_the_sweep_has_its_map_reset(
        self, db_session: Session, u1: MockU1, stored_maps: dict
    ) -> None:
        job = _stranded(
            db_session,
            _printer(db_session, u1.base_url),
            stored_maps,
            age=timedelta(seconds=1),
            claimed=True,
        )
        u1.dirty_map(PERMUTED)
        claims = tool_maps.stranded_claims()
        printer_jobs.reconcile_stranded_dispatches()

        _recover(job_ids=claims)

        assert _reload(db_session, job).error == "dispatch_outcome_unknown"
        assert u1.map() == IDENTITY


class TestPostPrintReset:
    def _observe(self, session: Session, u1: MockU1, maps: dict, end) -> None:
        printer = _printer(session, u1.base_url)
        job = _job(session, printer, a_gcode_artifact(session), PrintJobState.STARTED)
        maps[job.id] = [2, 0]
        provider = _build_provider(printer)
        hub = PrinterHub(provider_builder=_build_provider)
        u1.fault(keep_map_after_print=True)
        u1.dirty_map(PERMUTED)
        u1.print_file(REMOTE)

        async def observe() -> None:
            async def tick() -> None:
                status = (await provider.query_status())["result"]["status"]
                await hub._handle_status(printer.id, status, client=provider)

            await tick()
            assert len(u1.writes()) == 4, "no write while printing"
            end()
            await tick()
            await tick()

        asyncio.run(observe())

    @pytest.mark.parametrize("final", ["complete", "cancelled"])
    def test_a_finished_mapped_print_is_reset_once(
        self, db_session: Session, u1: MockU1, stored_maps: dict, final: str
    ) -> None:
        self._observe(db_session, u1, stored_maps, lambda: u1.patch(print_state=final))

        assert [line for line, _ok in u1.writes()[4:]] == map_lines(IDENTITY)
        assert u1.map() == IDENTITY

    def test_waits_until_the_printer_is_ready(
        self, db_session: Session, u1: MockU1, stored_maps: dict
    ) -> None:
        self._observe(
            db_session,
            u1,
            stored_maps,
            lambda: u1.patch(print_state="complete", idle_timeout_state="Printing"),
        )

        assert u1.map() == PERMUTED

    def test_the_setting_turns_the_reset_off(
        self,
        db_session: Session,
        u1: MockU1,
        stored_maps: dict,
    ) -> None:
        with patch.dict(_overlay, {"u1_reset_map_after_print": False}):
            self._observe(
                db_session, u1, stored_maps, lambda: u1.patch(print_state="complete")
            )

        assert u1.map() == PERMUTED
