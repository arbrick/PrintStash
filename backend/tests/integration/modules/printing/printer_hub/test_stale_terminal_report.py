"""A terminal report cannot finish a Moonraker job that PrintStash has not started.

Klipper keeps the last terminal state and filename until the file is reset, and
the same Artifact queued again gets the same remote filename.
"""

from __future__ import annotations

import pytest
from sqlmodel import Session, select

from app.core.time import utcnow
from app.db.models import File, Printer, PrinterProvider, PrintJob, PrintJobState
from app.modules.printing.printer_hub import PrinterHub
from tests.factories import a_gcode_artifact, build_print_job, build_printer

TERMINAL_REPORTS = [
    pytest.param("cancelled", PrintJobState.CANCELLED, id="cancelled"),
    pytest.param("complete", PrintJobState.COMPLETED, id="complete"),
    pytest.param("error", PrintJobState.FAILED, id="error"),
]


@pytest.fixture
def hub() -> PrinterHub:
    return PrinterHub()


@pytest.fixture
def printer(db_session: Session) -> Printer:
    return build_printer(db_session)


@pytest.fixture
def artifact(db_session: Session) -> File:
    return a_gcode_artifact(db_session, "requeued")


@pytest.fixture
def job_for(db_session: Session, printer: Printer, artifact: File):
    def _job(state: PrintJobState, **overrides) -> PrintJob:
        return build_print_job(
            db_session, artifact, printer=printer, state=state, **overrides
        )

    return _job


def _report(hub: PrinterHub, job: PrintJob, state: str) -> None:
    hub._sync_active_job_db(
        job.printer_id,
        state,
        job.remote_filename,
        0.5,
        {"state": state, "filename": job.remote_filename},
    )


def _rows(db_session: Session) -> list[PrintJob]:
    db_session.expire_all()
    return list(db_session.exec(select(PrintJob).order_by(PrintJob.id)).all())


class TestSyncActiveJob:
    @pytest.mark.parametrize(
        "waiting",
        [PrintJobState.QUEUED, PrintJobState.UPLOADING],
        ids=["queued", "uploading"],
    )
    @pytest.mark.parametrize(("report", "finished_state"), TERMINAL_REPORTS)
    def test_does_not_finish_a_job_that_has_not_started(
        self, hub, db_session, job_for, waiting, report, finished_state
    ):
        previous = job_for(finished_state, finished_at=utcnow())
        job = job_for(waiting)

        _report(hub, job, report)

        rows = _rows(db_session)
        assert [row.id for row in rows] == [previous.id, job.id]
        assert (rows[1].state, rows[1].finished_at) == (waiting, None)

    @pytest.mark.parametrize(
        "started",
        [PrintJobState.STARTED, PrintJobState.PRINTING, PrintJobState.PAUSED],
        ids=["started", "printing", "paused"],
    )
    @pytest.mark.parametrize(("report", "finished_state"), TERMINAL_REPORTS)
    def test_finishes_a_started_job(
        self, hub, db_session, job_for, started, report, finished_state
    ):
        job = job_for(started, started_at=utcnow())

        _report(hub, job, report)

        (row,) = _rows(db_session)
        assert row.state == finished_state
        assert row.finished_at is not None

    def test_reaches_the_started_job_behind_a_queued_copy(
        self, hub, db_session, job_for
    ):
        running = job_for(PrintJobState.PRINTING, started_at=utcnow())
        waiting = job_for(PrintJobState.QUEUED)

        _report(hub, waiting, "cancelled")

        assert [(row.id, row.state) for row in _rows(db_session)] == [
            (running.id, PrintJobState.CANCELLED),
            (waiting.id, PrintJobState.QUEUED),
        ]

    def test_ignores_the_cached_job_once_it_is_queued_again(
        self, hub, db_session, job_for
    ):
        job = job_for(PrintJobState.QUEUED)
        hub._active_job_cache[job.printer_id] = (job.remote_filename, job.id)

        _report(hub, job, "cancelled")

        assert _rows(db_session)[0].state == PrintJobState.QUEUED

    def test_records_a_print_of_a_queued_file_as_external(
        self, hub, db_session, job_for
    ):
        job = job_for(PrintJobState.QUEUED)

        _report(hub, job, "printing")

        assert [(row.source, row.state) for row in _rows(db_session)] == [
            ("vault", PrintJobState.QUEUED),
            ("external", PrintJobState.PRINTING),
        ]

    @pytest.mark.parametrize(("report", "finished_state"), TERMINAL_REPORTS)
    def test_captures_an_unrecorded_external_print_once(
        self, hub, db_session, job_for, report, finished_state
    ):
        job = job_for(PrintJobState.QUEUED)

        _report(hub, job, report)
        _report(hub, job, report)

        assert [(row.source, row.state) for row in _rows(db_session)] == [
            ("vault", PrintJobState.QUEUED),
            ("external", finished_state),
        ]

    def test_leaves_other_providers_matching_by_filename(
        self, hub, db_session, artifact
    ):
        printer = build_printer(
            db_session,
            provider=PrinterProvider.OCTOPRINT,
            octoprint_url="http://10.0.0.2",
        )
        job = build_print_job(
            db_session, artifact, printer=printer, state=PrintJobState.UPLOADING
        )

        _report(hub, job, "cancelled")

        assert _rows(db_session)[0].state == PrintJobState.CANCELLED
