"""A job's tool map decides which physical tool each file tool is judged against.

Without the map, file tool `i` is compared with the printer's `tool{i}`. With
one, it is compared with `tool{tool_map[i]}`, because that is where the print
will actually draw its filament. Material type decides blocking; a missing map
keeps the old tool-for-tool reading.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from sqlmodel import Session

from app.db.models import (
    CompatibilityPolicy,
    File,
    Printer,
    PrinterStatus,
    PrintJobState,
    RoutingStrategy,
    User,
)
from app.modules.printing import fleet, materials
from app.schemas.fleet import BatchCreate, QueueJobCreate, QueueJobUpdate
from app.schemas.materials import (
    ManualMaterialStateUpdate,
    MaterialSlotWrite,
    MaterialToolWrite,
)
from tests.factories import (
    a_gcode_artifact,
    build_material_requirement,
    build_print_job,
    build_printer,
)
from tests.integration.modules.printing.fleet.conftest import snapshot_for

MISMATCH = "material_mismatch_confirmation_required"


def _load(
    session: Session, printer: Printer, user: User, materials_by_tool: dict[int, str]
) -> None:
    slots = []
    for index in range(4):
        material = materials_by_tool.get(index)
        slots.append(
            MaterialSlotWrite(
                slot_key=f"slot{index}",
                label=f"Slot {index}",
                tool_key=f"tool{index}",
                state="loaded" if material else "empty",
                material_type=material,
            )
        )
    materials.replace_manual_state(
        session,
        int(printer.id),
        ManualMaterialStateUpdate(
            tools=[
                MaterialToolWrite(tool_key=f"tool{i}", label=f"Tool {i}")
                for i in range(4)
            ],
            slots=slots,
        ),
        user,
    )


def _u1(session: Session, user: User, name: str = "U1") -> Printer:
    printer = build_printer(
        session,
        name=name,
        moonraker_url=f"http://{name.lower()}",
        status=PrinterStatus.READY,
    )
    _load(session, printer, user, {0: "PLA", 1: "PETG", 3: "PETG"})
    return printer


def _mapped_artifact(
    session: Session, material: str = "PETG", name: str = "Dual"
) -> File:
    file = a_gcode_artifact(session, name)
    for index in range(2):
        build_material_requirement(
            session, file, tool_index=index, material_type=material
        )
    return file


def _enqueue(
    session: Session,
    user: User,
    file: File,
    printer: Printer,
    tool_map: list[int] | None,
    policy: CompatibilityPolicy = CompatibilityPolicy.SAFE,
):
    return fleet.enqueue_job(
        session,
        QueueJobCreate(
            file_id=int(file.id),
            strategy="manual",
            printer_id=int(printer.id),
            compatibility_policy=policy,
            tool_map=tool_map,
        ),
        user,
    )


class TestEnqueueWithToolMap:
    def test_accepts_a_map_onto_matching_slots(
        self, db_session: Session, operator: User
    ) -> None:
        printer = _u1(db_session, operator)

        job = _enqueue(
            db_session, operator, _mapped_artifact(db_session), printer, [1, 3]
        )

        assert job.printer_id == printer.id
        assert job.tool_map == [1, 3]

    def test_refuses_a_map_onto_a_different_material(
        self, db_session: Session, operator: User
    ) -> None:
        printer = _u1(db_session, operator)

        with pytest.raises(fleet.FleetError) as error:
            _enqueue(
                db_session, operator, _mapped_artifact(db_session), printer, [0, 1]
            )

        assert error.value.code == MISMATCH

    def test_a_pla_file_onto_petg_slots_needs_the_override(
        self, db_session: Session, operator: User
    ) -> None:
        printer = _u1(db_session, operator)
        pla = _mapped_artifact(db_session, "PLA", "Pla dual")

        with pytest.raises(fleet.FleetError) as error:
            _enqueue(db_session, operator, pla, printer, [1, 3])
        job = _enqueue(
            db_session,
            operator,
            pla,
            printer,
            [1, 3],
            CompatibilityPolicy.ALLOW_MISMATCH,
        )

        assert error.value.code == MISMATCH
        assert job.printer_id == printer.id

    def test_no_map_keeps_the_tool_for_tool_reading(
        self, db_session: Session, operator: User
    ) -> None:
        printer = _u1(db_session, operator)

        with pytest.raises(fleet.FleetError) as error:
            _enqueue(db_session, operator, _mapped_artifact(db_session), printer, None)

        assert error.value.code == MISMATCH


class TestQueueUpdateWithToolMap:
    def test_moving_a_mapped_job_to_a_printer_judges_the_mapped_slots(
        self, db_session: Session, operator: User
    ) -> None:
        printer = _u1(db_session, operator)
        file = _mapped_artifact(db_session)
        job = build_print_job(db_session, file, tool_map=[1, 3])

        changed = fleet.update_queue_job(
            db_session,
            int(job.id),
            QueueJobUpdate(strategy="manual", printer_id=int(printer.id)),
            operator,
        )

        assert changed.printer_id == printer.id
        assert changed.blocked_reason is None

    def test_a_job_mapped_onto_wrong_slots_is_refused_on_move(
        self, db_session: Session, operator: User
    ) -> None:
        printer = _u1(db_session, operator)
        job = build_print_job(db_session, _mapped_artifact(db_session), tool_map=[0, 1])

        with pytest.raises(fleet.FleetError) as error:
            fleet.update_queue_job(
                db_session,
                int(job.id),
                QueueJobUpdate(strategy="manual", printer_id=int(printer.id)),
                operator,
            )

        assert error.value.code == MISMATCH


class TestRoutingWithToolMap:
    def test_auto_routing_picks_the_printer_with_the_mapped_slots_loaded(
        self, db_session: Session, operator: User
    ) -> None:
        wrong = build_printer(
            db_session,
            name="Wrong",
            moonraker_url="http://wrong",
            status=PrinterStatus.READY,
        )
        _load(db_session, wrong, operator, {0: "PETG", 1: "PETG", 2: "PLA", 3: "PLA"})
        right = _u1(db_session, operator, "Right")
        file = _mapped_artifact(db_session)

        chosen, blocked = fleet.choose_printer(
            db_session,
            RoutingStrategy.LEAST_BUSY,
            None,
            snapshot=snapshot_for(db_session, file),
            file_id=int(file.id),
            tool_map=[1, 3],
        )
        unmapped, _ = fleet.choose_printer(
            db_session,
            RoutingStrategy.LEAST_BUSY,
            None,
            snapshot=snapshot_for(db_session, file),
            file_id=int(file.id),
        )

        assert blocked is None
        assert chosen.id == right.id
        assert unmapped.id == wrong.id

    @pytest.mark.parametrize("target", [1, 2])
    def test_one_loaded_slot_does_not_stand_in_for_an_empty_mapped_slot(
        self, db_session: Session, operator: User, target: int
    ) -> None:
        printer = _u1(db_session, operator)
        _load(db_session, printer, operator, {0: "PETG"})
        file = a_gcode_artifact(db_session, "Single")
        build_material_requirement(db_session, file, material_type="PETG")

        with pytest.raises(fleet.FleetError) as error:
            _enqueue(db_session, operator, file, printer, [target])
        confirmed = _enqueue(
            db_session,
            operator,
            file,
            printer,
            [target],
            CompatibilityPolicy.ALLOW_MISMATCH,
        )

        assert error.value.code == MISMATCH
        assert confirmed.printer_id == printer.id

    def test_the_only_loaded_slot_is_accepted_when_it_is_the_mapped_one(
        self, db_session: Session, operator: User
    ) -> None:
        printer = _u1(db_session, operator)
        _load(db_session, printer, operator, {3: "PETG"})
        file = a_gcode_artifact(db_session, "Single")
        build_material_requirement(db_session, file, material_type="PETG")

        job = _enqueue(db_session, operator, file, printer, [3])

        assert job.printer_id == printer.id


class TestRetryWithToolMap:
    @pytest.mark.parametrize(
        ("tool_map", "blocked"), [([1, 3], None), ([0, 1], MISMATCH)]
    )
    def test_a_retry_is_judged_against_the_mapped_slots(
        self,
        db_session: Session,
        operator: User,
        tool_map: list[int],
        blocked: str | None,
    ) -> None:
        printer = _u1(db_session, operator)
        job = build_print_job(
            db_session,
            _mapped_artifact(db_session),
            printer=printer,
            state=PrintJobState.FAILED,
            retryable=True,
            tool_map=tool_map,
        )

        retried = fleet.retry_queue_job(db_session, int(job.id), operator)

        assert retried.state == PrintJobState.QUEUED
        assert retried.blocked_reason == blocked


class TestBatchWithToolMap:
    def test_a_batch_cannot_carry_a_tool_map(self) -> None:
        with pytest.raises(ValidationError) as error:
            BatchCreate(file_id=1, quantity=1, tool_map=[1, 3])

        assert [(item["type"], item["loc"]) for item in error.value.errors()] == [
            ("extra_forbidden", ("tool_map",))
        ]

    def test_a_batch_keeps_the_tool_for_tool_reading(
        self, db_session: Session, operator: User
    ) -> None:
        printer = _u1(db_session, operator)
        file = _mapped_artifact(db_session)

        with pytest.raises(fleet.FleetError) as error:
            fleet.create_batch(
                db_session,
                BatchCreate(
                    file_id=int(file.id),
                    quantity=2,
                    strategy="manual",
                    printer_id=int(printer.id),
                ),
                operator,
            )

        assert error.value.code == MISMATCH
