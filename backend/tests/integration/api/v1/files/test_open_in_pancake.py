"""``POST /files/{id}/open-in-pancake`` hands one readable source model to Pancake.

It ships file bytes and a token to another server, so these tests go red if a
caller without VIEW or without a login can trigger it, or an unsafe link comes back.
"""

from __future__ import annotations

import json
from email.parser import BytesParser
from email.policy import default
from pathlib import Path

import httpx
import pytest
import respx
from jsonschema import Draft202012Validator
from pydantic import SecretStr
from sqlmodel import Session

from app.core.config import settings
from app.db.models import ApiKeyAccess, CollectionRole, FileType
from app.modules.identity import auth
from app.modules.printing import pancake
from app.modules.storage.storage_backend.runtime import get_backend
from tests._env import use_local_storage
from tests.factories import bearer, build_stored_file
from tests.paths import FIXTURES_DIR

SERVER = "http://pancake:6868"
HANDOFF_ID = "0123456789abcdef" * 2
OPEN_URL = f"http://slicer.lan/?handoff={HANDOFF_ID}"
STL = b"solid cube\nendsolid cube\n"
SCHEMA = json.loads(
    (FIXTURES_DIR / "contracts" / "handoff-meta.v1.schema.json").read_text()
)


@pytest.fixture(autouse=True)
def _configured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    use_local_storage(tmp_path)
    pancake.reset_probe_cache()
    monkeypatch.setattr(settings.frozen, "pancake_url", SERVER)
    monkeypatch.setattr(settings.frozen, "pancake_token", SecretStr("env-token"))


@pytest.fixture
def server():
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{SERVER}/api/healthz").respond(200)
        router.get(f"{SERVER}/api/about", name="about").respond(
            200, json={"handoffs": True}
        )
        router.post(f"{SERVER}/api/v1/handoffs", name="create").respond(
            201,
            json={
                "id": HANDOFF_ID,
                "open_url": OPEN_URL,
                "expires": "2026-12-07T10:00:00Z",
            },
        )
        yield router


@pytest.fixture
def stored(db_session: Session, make_collection, make_model):
    collection = make_collection("Workshop")
    model = make_model("cube", name="Cube", collection=collection)

    def build(filename: str = "cube.stl", file_type: FileType = FileType.STL):
        return build_stored_file(
            db_session,
            get_backend(),
            model,
            filename=filename,
            file_type=file_type,
            data=STL,
        )

    return collection, model, build


def _open(client, headers, file_id, body=None):
    return client.post(
        f"/api/v1/files/{file_id}/open-in-pancake", headers=headers, json=body
    )


def _parts(request: httpx.Request) -> dict:
    message = BytesParser(policy=default).parsebytes(
        b"Content-Type: "
        + request.headers["content-type"].encode()
        + b"\r\n\r\n"
        + request.read()
    )
    return {
        part.get_param("name", header="content-disposition"): part
        for part in message.iter_parts()
    }


def _meta(server) -> dict:
    meta = _parts(server["create"].calls.last.request)["meta"]
    assert meta.get_content_type() == "application/json"
    value = json.loads(meta.get_payload(decode=True))
    Draft202012Validator(SCHEMA).validate(value)
    return value


class TestOpenInPancake:
    def test_returns_the_link_pancake_built(
        self, client, auth_headers, stored, server
    ) -> None:
        _, _, build = stored
        file = build()

        response = _open(client, auth_headers, file.id)

        assert response.json() == {
            "open_url": OPEN_URL,
            "handoff_id": HANDOFF_ID,
            "expires": "2026-12-07T10:00:00Z",
        }

    def test_sends_the_bytes_and_a_schema_valid_meta(
        self, client, auth_headers, stored, server
    ) -> None:
        _, model, build = stored
        file = build()

        _open(client, auth_headers, file.id)

        request = server["create"].calls.last.request
        part = _parts(request)["file"]
        assert request.headers["Authorization"] == "Bearer env-token"
        assert (part.get_filename(), part.get_payload(decode=True)) == ("cube.stl", STL)
        assert _meta(server) == {
            "version": 1,
            "source": {"app": "printstash", "label": "Cube"},
            "ref": {"model_id": model.id, "file_id": file.id},
            "import": {"mode": "ask", "new_project": False},
            "return": {"destination": "printstash"},
            "actor": {"user_hint": "test-writer"},
        }

    def test_adds_the_back_link_and_configured_printer(
        self, client, auth_headers, stored, server, monkeypatch
    ) -> None:
        _, model, build = stored
        monkeypatch.setattr(settings.frozen, "public_url", "http://stash.lan/")
        monkeypatch.setattr(settings.frozen, "pancake_printer", "Snapmaker U1")

        _open(client, auth_headers, build().id)

        meta = _meta(server)
        assert meta["source"]["url"] == f"http://stash.lan/models/{model.id}"
        assert meta["import"]["printer"] == "Snapmaker U1"

    def test_the_request_overrides_the_configuration(
        self, client, auth_headers, stored, server, monkeypatch
    ) -> None:
        _, _, build = stored
        monkeypatch.setattr(settings.frozen, "pancake_printer", "Snapmaker U1")

        _open(
            client,
            auth_headers,
            build().id,
            {"printer": "", "import_mode": "objects", "new_project": True},
        )

        assert _meta(server)["import"] == {"mode": "objects", "new_project": True}

    def test_carries_the_configured_print_profile_only_when_set(
        self, client, auth_headers, stored, server, monkeypatch
    ) -> None:
        _, _, build = stored
        file = build()
        _open(client, auth_headers, file.id)
        assert "process" not in _meta(server)["import"]

        monkeypatch.setattr(settings.frozen, "pancake_process", "0.20mm Standard")
        _open(client, auth_headers, file.id)
        assert _meta(server)["import"]["process"] == "0.20mm Standard"

        _open(client, auth_headers, file.id, {"process": "Draft"})
        assert _meta(server)["import"]["process"] == "Draft"

        _open(client, auth_headers, file.id, {"process": ""})
        assert "process" not in _meta(server)["import"]

    @pytest.mark.parametrize("filename", ["part.3MF", "part.obj", "part.step", "p.stp"])
    def test_accepts_every_importable_source_type(
        self, client, auth_headers, stored, server, filename
    ) -> None:
        _, _, build = stored

        response = _open(client, auth_headers, build(filename).id)

        assert response.status_code == 200

    def test_refuses_other_types_before_calling_pancake(
        self, client, auth_headers, stored, server
    ) -> None:
        _, _, build = stored
        file = build("part.gcode", FileType.GCODE)

        response = _open(client, auth_headers, file.id)

        assert response.status_code == 422
        assert response.json()["detail"] == "pancake_file_type_unsupported"
        assert server["create"].call_count == 0

    def test_reports_an_unconfigured_integration(
        self, client, auth_headers, stored, monkeypatch
    ) -> None:
        _, _, build = stored
        monkeypatch.setattr(settings.frozen, "pancake_url", "")

        response = _open(client, auth_headers, build().id)

        assert response.status_code == 409
        assert response.json()["detail"] == "pancake_not_configured"

    def test_a_viewer_of_the_collection_may_open(
        self, client, stored, server, make_user, grant_role
    ) -> None:
        collection, _, build = stored
        user = make_user("viewer")
        grant_role(user, collection, CollectionRole.VIEW)

        response = _open(client, bearer(user), build().id)

        assert response.status_code == 200

    def test_refuses_a_user_without_view(
        self, client, stored, server, make_user
    ) -> None:
        _, _, build = stored

        response = _open(client, bearer(make_user("outsider")), build().id)

        assert response.status_code == 403
        assert server["create"].call_count == 0

    def test_refuses_a_scoped_api_key(
        self, client, db_session, stored, server, make_user
    ) -> None:
        _, _, build = stored
        user = make_user("service", superuser=True)
        _, plaintext = auth.create_api_key(
            db_session, user.id, "k", access=ApiKeyAccess.LIBRARY_WRITE
        )

        response = _open(client, {"Authorization": f"Bearer {plaintext}"}, build().id)

        assert response.status_code == 403
        assert response.json()["detail"] == "api_key_permission_denied"
        assert server["create"].call_count == 0

    def test_answers_not_found_for_an_unknown_file(self, client, auth_headers) -> None:
        response = _open(client, auth_headers, 999)

        assert response.json()["detail"] == "file_not_found"

    def test_shows_the_probe_failure(
        self, client, auth_headers, stored, server
    ) -> None:
        _, _, build = stored
        server["about"].respond(200, json={"handoffs": False})

        response = _open(client, auth_headers, build().id)

        assert response.status_code == 502
        assert response.json()["detail"] == "pancake_handoffs_disabled"
        assert server["create"].call_count == 0

    @pytest.mark.parametrize(
        ("answer", "status", "code"),
        [
            pytest.param(httpx.Response(403), 502, "pancake_auth_failed", id="403"),
            pytest.param(httpx.Response(413), 502, "pancake_rejected", id="413"),
            pytest.param(
                httpx.Response(307, headers={"Location": "http://evil/"}),
                502,
                "pancake_rejected",
                id="redirect",
            ),
            pytest.param(
                httpx.Response(
                    201, json={"id": HANDOFF_ID, "open_url": "javascript:alert(1)"}
                ),
                502,
                "pancake_rejected",
                id="unsafe-link",
            ),
            pytest.param(
                httpx.Response(201, text="nope"),
                502,
                "pancake_rejected",
                id="not-json",
            ),
            pytest.param(
                httpx.ReadTimeout("slow"), 504, "pancake_timeout", id="timeout"
            ),
            pytest.param(
                httpx.ConnectError("secret-host:1"),
                502,
                "pancake_unreachable",
                id="refused",
            ),
        ],
    )
    def test_maps_every_failure_to_a_stable_code(
        self, client, auth_headers, stored, server, answer, status, code
    ) -> None:
        _, _, build = stored
        if isinstance(answer, httpx.Response):
            server["create"].return_value = answer
        else:
            server["create"].side_effect = answer

        response = _open(client, auth_headers, build().id)

        assert (response.status_code, response.json()) == (status, {"detail": code})
