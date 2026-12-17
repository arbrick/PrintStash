"""``tool_map`` on the send and queue routes, against the mock U1 on a real socket.

Request bodies are the contract's ``examples/openapi`` samples; the maps they
carry are the goldens in ``tests/testdata/contract-out``.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.api.v1 import printers as printers_api
from app.db.models import (
    ArtifactMaterialRequirement,
    File,
    Printer,
    PrinterStatus,
    PrintJob,
    PrintJobState,
    User,
)
from app.modules.printing import materials, printer_jobs
from app.modules.printing.printer_provider import (
    build_provider_registry,
    get_provider_client,
)
from app.schemas.materials import (
    ManualMaterialStateUpdate,
    MaterialSlotWrite,
    MaterialToolWrite,
)
from tests.factories import (
    a_gcode_artifact,
    build_print_job,
    build_printer,
    build_user,
)
from tests.fakes.snapmaker_u1 import MockU1, map_lines, running_u1
from tests.paths import TESTS_DIR

START = "POST /printer/print/start"


def _golden(label: str) -> list[int]:
    path = TESTS_DIR / "testdata" / "contract-out" / f"tool-map.v1.{label}.json"
    return json.loads(path.read_text())


@pytest.fixture(autouse=True)
def _use_threaded_db(threaded_hub_db: None) -> None:
    """Dispatch and the send route read job rows from worker threads."""


@pytest.fixture
def u1() -> Iterator[MockU1]:
    with running_u1() as mock:
        yield mock


class _Backend:
    def __init__(self, path: Path) -> None:
        self.path = path

    def exists(self, _key: str) -> bool:
        return True

    @contextmanager
    def local_path(self, _key: str):
        yield self.path


@pytest.fixture(autouse=True)
def _backend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gcode = tmp_path / "part.gcode"
    gcode.write_text("G28\nG1 X1 Y1\n")
    stored = _Backend(gcode)
    monkeypatch.setattr(printer_jobs, "get_backend", lambda: stored)
    monkeypatch.setattr(printers_api, "get_backend", lambda: stored)


def _printer(session: Session, u1: MockU1, variant: str = "snapmaker_u1") -> Printer:
    return build_printer(session, moonraker_url=u1.base_url, provider_variant=variant)


def _gcode_needing(session: Session, *materials: str) -> File:
    artifact = a_gcode_artifact(session, dispatchable=True)
    for index, material in enumerate(materials):
        session.add(
            ArtifactMaterialRequirement(
                file_id=artifact.id, tool_index=index, material_type=material
            )
        )
    session.commit()
    return artifact


def _stored_jobs(session: Session) -> list[PrintJob]:
    session.expire_all()
    return list(session.exec(select(PrintJob)).all())


def _send_body(artifact: File, **overrides: object) -> dict:
    return {
        "file_id": artifact.id,
        "start_print": True,
        "remote_filename": "cube.gcode",
        "tool_map": _golden("send"),
        **overrides,
    }


def _queue_body(artifact: File, printer: Printer, **overrides: object) -> dict:
    return {
        "file_id": artifact.id,
        "printer_id": printer.id,
        "strategy": "manual",
        "tool_map": _golden("queue"),
        **overrides,
    }


def _send(client: TestClient, headers: dict, printer: Printer, body: dict):
    return client.post(
        f"/api/v1/printers/{printer.id}/send", json=body, headers=headers
    )


def _queue(client: TestClient, headers: dict, body: dict):
    return client.post("/api/v1/fleet/queue", json=body, headers=headers)


def _dispatch() -> None:
    registry = build_provider_registry()
    asyncio.run(
        printer_jobs.dispatch_next(
            lambda printer: get_provider_client(printer, registry=registry)
        )
    )


class TestUnmappedStartOnABusyPrinter:
    def test_an_immediate_send_fails(
        self, client: TestClient, auth_headers: dict, db_session: Session, u1: MockU1
    ) -> None:
        printer = _printer(db_session, u1)
        artifact = _gcode_needing(db_session)
        u1.fault(busy_at_start=True)
        body = {"file_id": artifact.id, "start_print": True}

        reply = _send(client, auth_headers, printer, body)

        assert reply.status_code == 502, reply.text
        [job] = _stored_jobs(db_session)
        assert job.state == PrintJobState.FAILED
        assert u1.events().count(START) == 1
        assert u1.writes() == []

    def test_starting_a_file_on_the_printer_fails(
        self, client: TestClient, auth_headers: dict, db_session: Session, u1: MockU1
    ) -> None:
        printer = _printer(db_session, u1)
        u1.put_file("part.gcode")
        u1.fault(busy_at_start=True)

        reply = client.post(
            f"/api/v1/printers/{printer.id}/start",
            json={"remote_filename": "part.gcode"},
            headers=auth_headers,
        )

        assert reply.status_code == 502, reply.text
        [job] = _stored_jobs(db_session)
        assert job.state == PrintJobState.FAILED
        assert u1.writes() == []


class TestSendWithToolMap:
    def test_the_map_reaches_the_printer(
        self, client: TestClient, auth_headers: dict, db_session: Session, u1: MockU1
    ) -> None:
        printer = _printer(db_session, u1)
        artifact = _gcode_needing(db_session, "PLA", "PLA")

        reply = _send(client, auth_headers, printer, _send_body(artifact))

        assert reply.status_code == 200, reply.text
        assert reply.json()["tool_map"] == [2, 0]
        assert _stored_jobs(db_session)[0].tool_map == [2, 0]
        assert u1.events()[-5:] == [*map_lines([2, 0, 1, 3]), START]

    def test_a_plain_send_stores_no_map(
        self, client: TestClient, auth_headers: dict, db_session: Session, u1: MockU1
    ) -> None:
        printer = _printer(db_session, u1, "generic")
        artifact = _gcode_needing(db_session)
        body = {"file_id": artifact.id, "start_print": False}

        reply = _send(client, auth_headers, printer, body)

        assert reply.status_code == 200, reply.text
        assert reply.json()["tool_map"] is None
        assert _stored_jobs(db_session)[0].tool_map is None

    @pytest.mark.parametrize(
        "overrides",
        [
            {"tool_map": _golden("duplicate.invalid")},
            {"tool_map": _golden("five-filaments.invalid")},
            {"tool_map": []},
            {"tool_map": [4, 0]},
            {"tool_map": [True, 0]},
            {"tool_map": [2.0, 0]},
            {"tool_map": "20"},
            {"tool_map": [2]},
            {"start_print": False},
        ],
    )
    def test_an_invalid_map_is_unprocessable(
        self,
        client: TestClient,
        auth_headers: dict,
        db_session: Session,
        u1: MockU1,
        overrides: dict,
    ) -> None:
        printer = _printer(db_session, u1)
        artifact = _gcode_needing(db_session, "PLA", "PLA")

        reply = _send(client, auth_headers, printer, _send_body(artifact, **overrides))

        assert (reply.status_code, reply.json()["detail"]) == (422, "tool_map_invalid")
        assert _stored_jobs(db_session) == []
        assert u1.log() == []

    def test_a_generic_printer_does_not_support_a_map(
        self, client: TestClient, auth_headers: dict, db_session: Session, u1: MockU1
    ) -> None:
        printer = _printer(db_session, u1, "generic")
        artifact = _gcode_needing(db_session, "PLA", "PLA")

        reply = _send(client, auth_headers, printer, _send_body(artifact))

        assert reply.status_code == 409
        assert reply.json()["detail"] == "tool_map_unsupported"
        assert _stored_jobs(db_session) == []

    def test_an_empty_mapped_slot_is_refused_before_upload(
        self, client: TestClient, auth_headers: dict, db_session: Session, u1: MockU1
    ) -> None:
        printer = _printer(db_session, u1)
        artifact = _gcode_needing(db_session, "PLA", "PLA")
        u1.patch(filament={"exist": [True, True, False, True]})

        reply = _send(client, auth_headers, printer, _send_body(artifact))

        assert reply.status_code == 409
        assert reply.json()["detail"] == "printer_slot_mismatch"
        assert _stored_jobs(db_session) == []
        assert u1.log() == []

    def test_a_rejected_map_write_is_upstream_with_the_same_code(
        self, client: TestClient, auth_headers: dict, db_session: Session, u1: MockU1
    ) -> None:
        printer = _printer(db_session, u1)
        artifact = _gcode_needing(db_session, "PLA", "PLA")
        u1.fault(reject_map=True)

        reply = _send(client, auth_headers, printer, _send_body(artifact))

        assert reply.status_code == 502
        assert reply.json()["detail"] == "printer_map_rejected"
        job = _stored_jobs(db_session)[0]
        assert (job.state, job.error) == (PrintJobState.FAILED, "printer_map_rejected")

    def test_an_unknown_field_is_still_refused(
        self, client: TestClient, auth_headers: dict, db_session: Session, u1: MockU1
    ) -> None:
        printer = _printer(db_session, u1)

        reply = _send(client, auth_headers, printer, {"file_id": 1, "toolmap": [0]})

        assert reply.status_code == 422
        assert reply.json()["detail"] == "request_validation_failed"


class TestQueueWithToolMap:
    def test_a_queued_map_is_applied_at_dispatch(
        self, client: TestClient, auth_headers: dict, db_session: Session, u1: MockU1
    ) -> None:
        printer = _printer(db_session, u1)
        artifact = _gcode_needing(db_session, "PLA", "PETG")

        reply = _queue(client, auth_headers, _queue_body(artifact, printer))
        _dispatch()

        assert reply.status_code == 201, reply.text
        assert reply.json()["tool_map"] == [1, 3]
        job = _stored_jobs(db_session)[0]
        assert (job.state, job.tool_map) == (PrintJobState.STARTED, [1, 3])
        assert u1.events()[-5:] == [*map_lines([1, 3, 0, 2]), START]

    @pytest.mark.parametrize(
        "overrides",
        [
            {"tool_map": _golden("five-filaments.invalid")},
            {"tool_map": _golden("duplicate.invalid")},
            {"tool_map": [1]},
            {"strategy": "least_busy"},
            {"strategy": "least_busy", "printer_id": None},
            {"printer_id": None},
        ],
    )
    def test_an_invalid_queued_map_is_unprocessable(
        self,
        client: TestClient,
        auth_headers: dict,
        db_session: Session,
        u1: MockU1,
        overrides: dict,
    ) -> None:
        printer = _printer(db_session, u1)
        artifact = _gcode_needing(db_session, "PLA", "PETG")
        body = _queue_body(artifact, printer, **overrides)

        reply = _queue(client, auth_headers, body)

        assert (reply.status_code, reply.json()["detail"]) == (422, "tool_map_invalid")
        assert _stored_jobs(db_session) == []

    def test_a_generic_printer_does_not_support_a_queued_map(
        self, client: TestClient, auth_headers: dict, db_session: Session, u1: MockU1
    ) -> None:
        printer = _printer(db_session, u1, "generic")
        artifact = _gcode_needing(db_session, "PLA", "PETG")

        reply = _queue(client, auth_headers, _queue_body(artifact, printer))

        assert reply.status_code == 409
        assert reply.json()["detail"] == "tool_map_unsupported"
        assert _stored_jobs(db_session) == []

    def test_a_slot_emptied_before_dispatch_fails_the_job_without_upload(
        self, client: TestClient, auth_headers: dict, db_session: Session, u1: MockU1
    ) -> None:
        printer = _printer(db_session, u1)
        artifact = _gcode_needing(db_session, "PLA", "PLA")
        body = _queue_body(artifact, printer, tool_map=_golden("send"))
        assert _queue(client, auth_headers, body).status_code == 201
        u1.patch(filament={"exist": [True, True, False, True]})

        _dispatch()

        job = _stored_jobs(db_session)[0]
        assert (job.state, job.error) == (
            PrintJobState.FAILED,
            "printer_slot_mismatch",
        )
        assert u1.log() == []


MISMATCH = "material_mismatch_confirmation_required"
SLOTS = ["PLA", "PETG", None, "PETG"]


def _hardware_printer(session: Session, u1: MockU1, user: User) -> Printer:
    printer = build_printer(
        session,
        moonraker_url=u1.base_url,
        provider_variant="snapmaker_u1",
        status=PrinterStatus.READY,
    )
    materials.replace_manual_state(
        session,
        int(printer.id),
        ManualMaterialStateUpdate(
            tools=[
                MaterialToolWrite(tool_key=f"tool{index}", label=f"Tool {index}")
                for index in range(len(SLOTS))
            ],
            slots=[
                MaterialSlotWrite(
                    slot_key=f"slot{index}",
                    label=f"Slot {index}",
                    tool_key=f"tool{index}",
                    state="loaded" if material else "empty",
                    material_type=material,
                )
                for index, material in enumerate(SLOTS)
            ],
        ),
        user,
    )
    u1.patch(
        filament={
            "type": [material or "" for material in SLOTS],
            "exist": [material is not None for material in SLOTS],
        }
    )
    return printer


class TestSendMaterialCheckWithToolMap:
    def test_a_map_onto_matching_slots_is_sent(
        self, client: TestClient, auth_headers: dict, db_session: Session, u1: MockU1
    ) -> None:
        printer = _hardware_printer(db_session, u1, build_user(db_session, superuser=True))
        artifact = _gcode_needing(db_session, "PETG", "PETG")
        body = _send_body(artifact, tool_map=[1, 3], compatibility_policy="safe")

        reply = _send(client, auth_headers, printer, body)

        assert reply.status_code == 200, reply.text
        assert u1.events()[-1] == START

    @pytest.mark.parametrize("tool_map", [[0, 1], [1, 2]])
    def test_a_map_onto_a_wrong_or_empty_slot_needs_confirmation(
        self,
        client: TestClient,
        auth_headers: dict,
        db_session: Session,
        u1: MockU1,
        tool_map: list[int],
    ) -> None:
        printer = _hardware_printer(db_session, u1, build_user(db_session, superuser=True))
        artifact = _gcode_needing(db_session, "PETG", "PETG")
        body = _send_body(artifact, tool_map=tool_map, compatibility_policy="safe")

        reply = _send(client, auth_headers, printer, body)

        assert (reply.status_code, reply.json()["detail"]) == (409, MISMATCH)
        assert _stored_jobs(db_session) == []
        assert u1.log() == []

    def test_a_mismatch_is_sent_when_allowed(
        self, client: TestClient, auth_headers: dict, db_session: Session, u1: MockU1
    ) -> None:
        printer = _hardware_printer(db_session, u1, build_user(db_session, superuser=True))
        artifact = _gcode_needing(db_session, "PETG", "PETG")
        body = _send_body(
            artifact, tool_map=[0, 1], compatibility_policy="allow_mismatch"
        )

        reply = _send(client, auth_headers, printer, body)

        assert reply.status_code == 200, reply.text
        assert u1.events()[-1] == START

    def test_an_empty_mapped_slot_is_refused_even_when_mismatch_is_allowed(
        self, client: TestClient, auth_headers: dict, db_session: Session, u1: MockU1
    ) -> None:
        printer = _hardware_printer(db_session, u1, build_user(db_session, superuser=True))
        artifact = _gcode_needing(db_session, "PETG", "PETG")
        body = _send_body(
            artifact, tool_map=[1, 2], compatibility_policy="allow_mismatch"
        )

        reply = _send(client, auth_headers, printer, body)

        assert (reply.status_code, reply.json()["detail"]) == (
            409,
            "printer_slot_mismatch",
        )
        assert u1.log() == []

    def test_a_send_without_a_map_keeps_the_tool_for_tool_reading(
        self, client: TestClient, auth_headers: dict, db_session: Session, u1: MockU1
    ) -> None:
        printer = _hardware_printer(db_session, u1, build_user(db_session, superuser=True))
        artifact = _gcode_needing(db_session, "PETG", "PETG")
        body = _send_body(artifact, tool_map=None, compatibility_policy="safe")

        reply = _send(client, auth_headers, printer, body)

        assert (reply.status_code, reply.json()["detail"]) == (409, MISMATCH)


class TestClaimWithToolMap:
    def test_starts_a_job_mapped_onto_matching_slots(
        self, client: TestClient, auth_headers: dict, db_session: Session, u1: MockU1
    ) -> None:
        printer = _hardware_printer(db_session, u1, build_user(db_session, superuser=True))
        artifact = _gcode_needing(db_session, "PETG", "PETG")
        body = _queue_body(
            artifact, printer, tool_map=[1, 3], compatibility_policy="safe"
        )
        reply = _queue(client, auth_headers, body)
        assert reply.status_code == 201, reply.text

        _dispatch()

        [job] = _stored_jobs(db_session)
        assert (job.state, job.blocked_reason) == (PrintJobState.STARTED, None)

    def test_a_job_mapped_onto_a_wrong_slot_is_blocked_at_the_claim(
        self, db_session: Session, u1: MockU1
    ) -> None:
        printer = _hardware_printer(db_session, u1, build_user(db_session, superuser=True))
        build_print_job(
            db_session,
            _gcode_needing(db_session, "PETG", "PETG"),
            printer=printer,
            state=PrintJobState.QUEUED,
            tool_map=[0, 1],
        )

        _dispatch()

        [job] = _stored_jobs(db_session)
        assert (job.state, job.blocked_reason) == (PrintJobState.QUEUED, MISMATCH)
        assert u1.log() == []
