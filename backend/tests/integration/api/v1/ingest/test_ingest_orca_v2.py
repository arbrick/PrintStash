"""Orca intake v2: explicit lineage, scoped keys, standalone fallback, retries.

A sender can name any `ref`, so the key owner's EDIT role is the only bound on
where a Revision lands. These tests go red if that bound, the retry identity or
the v1 behaviour moves.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.core.config import settings
from app.db.models import (
    ApiKeyAccess,
    CollectionRole,
    File,
    FileType,
    IngestRequest,
    Job,
    JobState,
    Model,
)
from app.modules.identity import auth
from tests._env import use_local_storage
from tests.factories import bearer
from tests.integration.api.v1._ingest_assertions import completed_job
from tests.paths import FIXTURES_DIR, TESTS_DIR

GCODE = (FIXTURES_DIR / "real_orca_ender3_benchy.gcode").read_bytes()
STL = b"solid cube\nendsolid cube\n"
SUBMISSION = "a" * 64


def _context(**extra) -> dict:
    golden = (
        TESTS_DIR
        / "testdata"
        / "contract-out"
        / "orca-native-context.v2.unmatched.json"
    )
    return {**json.loads(golden.read_text()), **extra}


def _ref(model: Model, file: File) -> dict:
    return {"model_id": model.id, "file_id": file.id}


def _post(client: TestClient, headers: dict, context: dict, **data: str):
    return client.post(
        "/api/v1/ingest/orca",
        headers=headers,
        files={"file": ("cube.gcode", GCODE, "text/plain")},
        data={"native_context": json.dumps(context), **data},
    )


@pytest.fixture(autouse=True)
def _storage(tmp_path: Path) -> None:
    use_local_storage(tmp_path)


@pytest.fixture
def source(make_collection, make_model, make_file):
    collection = make_collection("Workshop")
    model = make_model("Cube", collection=collection)
    file = make_file(model, file_type=FileType.STL, filename="other-name.stl")
    return collection, model, file


@pytest.fixture
def service_key(db_session: Session, make_user, grant_role):
    """A dedicated non-superuser with a `library_upload` key."""

    def build(collection=None, role: CollectionRole = CollectionRole.EDIT):
        user = make_user("slicer-service")
        if collection is not None:
            grant_role(user, collection, role)
        key, plaintext = auth.create_api_key(
            db_session, user.id, "slicer", access=ApiKeyAccess.LIBRARY_UPLOAD
        )
        return user, key, {"Authorization": f"Bearer {plaintext}"}

    return build


class TestIngestOrcaRef:
    def test_attaches_the_revision_to_the_referenced_model(
        self, client, db_session, auth_headers, source, make_model, make_file
    ) -> None:
        _, model, file = source
        decoy = make_model("Decoy")
        make_file(decoy, file_type=FileType.STL, filename="cube.stl")

        payload = completed_job(
            client, _post(client, auth_headers, _context(ref=_ref(model, file)))
        )

        assert db_session.get(File, payload["file_id"]).model_id == model.id

    def test_returns_the_stored_context_in_model_detail(
        self, client, auth_headers, source
    ) -> None:
        _, model, file = source
        context = _context(
            ref=_ref(model, file),
            submitter={"app": "library-app"},
            requested_action="print",
        )
        payload = completed_job(client, _post(client, auth_headers, context))

        response = client.get(f"/api/v1/models/{model.id}", headers=auth_headers)

        stored = next(
            row["metadata"]["native_context"]
            for row in response.json()["files"]
            if row["id"] == payload["file_id"]
        )
        assert (
            stored["version"],
            stored["ref"],
            stored["submitter"]["app"],
            stored["requested_action"],
        ) == (2, context["ref"], "library-app", "print")

    def test_accepts_a_scoped_key_without_a_collection(
        self, client, db_session, source, service_key
    ) -> None:
        collection, model, file = source
        _, _, headers = service_key(collection)

        payload = completed_job(
            client, _post(client, headers, _context(ref=_ref(model, file)))
        )

        assert db_session.get(File, payload["file_id"]).model_id == model.id

    def test_ignores_a_sent_collection(
        self, client, db_session, source, service_key
    ) -> None:
        collection, model, file = source
        _, _, headers = service_key(collection)

        payload = completed_job(
            client,
            _post(
                client,
                headers,
                _context(ref=_ref(model, file)),
                collection="Somewhere/Else",
            ),
        )

        assert db_session.get(Model, payload["model_id"]).collection_id == collection.id

    def test_records_the_authenticated_key_with_the_request(
        self, client, db_session, source, service_key
    ) -> None:
        collection, model, file = source
        user, key, headers = service_key(collection)

        response = _post(client, headers, _context(ref=_ref(model, file)))

        request = db_session.get(IngestRequest, response.json()["job_id"])
        assert json.loads(request.selection_json)["authenticated"] == {
            "user_id": user.id,
            "api_key_id": key.id,
        }

    def test_rejects_a_file_of_another_model(
        self, client, db_session, auth_headers, source, make_model
    ) -> None:
        _, _, file = source
        other = make_model("Other")

        response = _post(client, auth_headers, _context(ref=_ref(other, file)))

        assert (response.status_code, response.json()["detail"]) == (
            422,
            "orca_source_ref_invalid",
        )
        assert db_session.exec(select(Job)).all() == []
        assert not settings.incoming_dir.exists() or not any(
            settings.incoming_dir.iterdir()
        )

    @pytest.mark.parametrize(
        ("file_type", "filename", "trashed"),
        [
            pytest.param(FileType.GCODE, "cube.gcode", False, id="gcode"),
            pytest.param(FileType.DXF, "cube.dxf", False, id="dxf"),
            pytest.param(FileType.STL, "cube.stl", True, id="trashed"),
        ],
    )
    def test_rejects_an_unusable_file(
        self,
        client,
        auth_headers,
        make_model,
        make_file,
        file_type,
        filename,
        trashed,
    ) -> None:
        model = make_model("Cube")
        file = make_file(model, file_type=file_type, filename=filename, trashed=trashed)

        response = _post(client, auth_headers, _context(ref=_ref(model, file)))

        assert response.json()["detail"] == "orca_source_ref_invalid"

    def test_rejects_a_key_owner_without_edit(
        self, client, source, service_key
    ) -> None:
        collection, model, file = source
        _, _, headers = service_key(collection, CollectionRole.VIEW)

        response = _post(client, headers, _context(ref=_ref(model, file)))

        assert (response.status_code, response.json()["detail"]) == (
            422,
            "orca_source_ref_invalid",
        )

    def test_rejects_half_a_ref(self, client, auth_headers) -> None:
        response = _post(client, auth_headers, _context(ref={"model_id": 1}))

        assert (response.status_code, response.json()["detail"]) == (
            422,
            "orca_source_ref_invalid",
        )

    def test_still_requires_a_collection_without_a_ref(
        self, client, source, service_key
    ) -> None:
        collection, _, _ = source
        _, _, headers = service_key(collection)

        response = _post(client, headers, _context())

        assert (response.status_code, response.json()["detail"]) == (
            403,
            "collection_required",
        )


class TestIngestOrcaStandaloneFallback:
    def test_creates_a_model_for_an_unmatched_filename(
        self, client, db_session, source, service_key
    ) -> None:
        collection, _, _ = source
        _, _, headers = service_key(collection)

        payload = completed_job(
            client, _post(client, headers, _context(), collection="Workshop")
        )

        model = db_session.get(Model, payload["model_id"])
        assert (model.name, model.collection_id) == ("cube", collection.id)

    def test_creates_a_model_for_an_ambiguous_filename(
        self, client, db_session, auth_headers, make_model, make_file
    ) -> None:
        existing = []
        for name in ("First", "Second"):
            model = make_model(name)
            make_file(model, file_type=FileType.STL, filename="cube.stl")
            existing.append(model.id)

        payload = completed_job(
            client,
            _post(client, auth_headers, _context(), model_name="Fresh cube"),
        )

        assert payload["model_id"] not in existing
        assert db_session.get(Model, payload["model_id"]).name == "Fresh cube"

    def test_keeps_the_404_in_strict_mode(self, client, auth_headers) -> None:
        response = _post(client, auth_headers, _context(), strict_mapping="true")

        assert (response.status_code, response.json()["detail"]) == (
            404,
            "orca_source_not_found",
        )

    def test_keeps_the_409_in_strict_mode(
        self, client, auth_headers, make_model, make_file
    ) -> None:
        for name in ("First", "Second"):
            make_file(make_model(name), file_type=FileType.STL, filename="cube.stl")

        response = _post(client, auth_headers, _context(), strict_mapping="true")

        assert response.json()["detail"] == "orca_source_ambiguous"


class TestIngestOrcaSubmission:
    def test_answers_a_repeat_with_the_existing_job(self, client, auth_headers) -> None:
        first = _post(client, auth_headers, _context(), submission_id=SUBMISSION)

        second = _post(
            client,
            auth_headers,
            _context(requested_action="print", submitter={"app": "library-app"}),
            submission_id=SUBMISSION.upper(),
        )

        assert second.status_code == 202, second.text
        assert (second.json()["job_id"], second.json()["duplicate"]) == (
            first.json()["job_id"],
            True,
        )

    def test_creates_one_revision_for_a_completed_repeat(
        self, client, db_session, auth_headers
    ) -> None:
        first = completed_job(
            client,
            _post(client, auth_headers, _context(), submission_id=SUBMISSION),
        )

        second = _post(client, auth_headers, _context(), submission_id=SUBMISSION)

        assert (second.json()["state"], second.json()["duplicate"]) == (
            "completed",
            True,
        )
        revisions = select(File.id).where(File.model_id == first["model_id"])
        assert db_session.exec(revisions).all() == [first["file_id"]]

    @pytest.mark.parametrize("state", [JobState.FAILED, JobState.CANCELLED])
    def test_releases_the_key_of_a_dead_job(
        self, client, db_session, auth_headers, state
    ) -> None:
        first = _post(client, auth_headers, _context(), submission_id=SUBMISSION)
        job = db_session.get(Job, first.json()["job_id"])
        job.state = state
        db_session.add(job)
        db_session.commit()

        second = _post(client, auth_headers, _context(), submission_id=SUBMISSION)

        assert second.json()["duplicate"] is False
        assert second.json()["job_id"] != first.json()["job_id"]

    def test_leaves_a_v1_repeat_as_a_new_job(
        self, client, auth_headers, make_model, make_file
    ) -> None:
        make_file(make_model("Cube"), file_type=FileType.STL, filename="cube.stl")
        context = _context(version=1, printer={}, filaments=[])
        first = _post(client, auth_headers, context, submission_id=SUBMISSION)

        second = _post(client, auth_headers, context, submission_id=SUBMISSION)

        assert second.json()["duplicate"] is False
        assert second.json()["job_id"] != first.json()["job_id"]


class TestIngestModelSubmission:
    def _post(self, client, headers, content: bytes = STL, **data: str):
        return client.post(
            "/api/v1/ingest/model",
            headers=headers,
            files={"file": ("cube.stl", content, "model/stl")},
            data=data,
        )

    def test_answers_a_repeat_with_the_existing_job(
        self, client, db_session, make_user
    ) -> None:
        headers = bearer(make_user("hub", superuser=True), scope="write")
        first = self._post(client, headers, submission_id=SUBMISSION)

        second = self._post(client, headers, submission_id=SUBMISSION)

        assert (second.json()["job_id"], second.json()["duplicate"]) == (
            first.json()["job_id"],
            True,
        )
        assert len(db_session.exec(select(Job)).all()) == 1
        assert len(list(settings.incoming_dir.iterdir())) == 1

    def test_treats_other_bytes_as_a_new_submission(self, client, auth_headers) -> None:
        self._post(client, auth_headers, submission_id=SUBMISSION)

        second = self._post(client, auth_headers, STL + b" ", submission_id=SUBMISSION)

        assert second.json()["duplicate"] is False

    def test_keeps_two_jobs_without_a_submission_id(
        self, client, db_session, auth_headers
    ) -> None:
        self._post(client, auth_headers)

        self._post(client, auth_headers)

        assert len(db_session.exec(select(Job)).all()) == 2

    def test_rejects_a_malformed_submission_id(
        self, client, db_session, auth_headers
    ) -> None:
        response = self._post(client, auth_headers, submission_id="nope")

        assert (response.status_code, response.json()["detail"]) == (
            422,
            "orca_submission_id_invalid",
        )
        assert db_session.exec(select(Job)).all() == []
