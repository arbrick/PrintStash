"""PancakeSlicer settings and status.

The stored token is a bearer credential for another server: these tests go red if
it can be read back, follows a changed address, or a stale editor wins.
"""

from __future__ import annotations

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import text
from sqlmodel import Session

from app.core.config import _overlay, settings
from app.db.models import SystemConfig
from app.modules.printing import pancake
from tests.factories import bearer

URL = "/api/v1/integrations/pancake"
STATUS = f"{URL}/status"
SERVER = "http://pancake:6868"
CONDITIONAL = "X-PrintStash-Edit-Contract"


@pytest.fixture(autouse=True)
def _fresh_probe() -> None:
    pancake.reset_probe_cache()


@pytest.fixture
def server():
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{SERVER}/api/healthz", name="healthz").respond(200)
        router.get(f"{SERVER}/api/about", name="about").respond(
            200, json={"handoffs": True}
        )
        yield router


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch):
    def configure(url: str = SERVER, token: str = "env-token") -> None:
        monkeypatch.setattr(settings.frozen, "pancake_url", url)
        monkeypatch.setattr(settings.frozen, "pancake_token", SecretStr(token))

    return configure


def _put(client: TestClient, headers: dict, **body):
    return client.put(URL, headers=headers, json=body)


class TestPancakeConfig:
    def test_is_off_by_default(self, client, auth_headers) -> None:
        response = client.get(URL, headers=auth_headers)

        assert response.json() == {
            "configured": False,
            "url": None,
            "printer": None,
            "process": None,
            "import_mode": "ask",
            "has_token": False,
            "reachable": None,
            "checked_at": None,
            "error": None,
        }
        assert response.headers["ETag"].startswith('"vault-config-e')

    @pytest.mark.parametrize("method", ["get", "put"])
    def test_requires_a_superuser(self, client, make_user, method) -> None:
        response = client.request(
            method, URL, headers=bearer(make_user("member")), json={}
        )

        assert response.status_code == 403

    def test_stores_the_token_encrypted_and_never_returns_it(
        self, client, auth_headers, db_session: Session, server
    ) -> None:
        response = _put(client, auth_headers, url=SERVER, token="s3cret")

        assert response.json()["has_token"] is True
        assert "s3cret" not in response.text
        stored = db_session.execute(
            text("SELECT pancake_token FROM system_config WHERE id=1")
        ).scalar_one()
        assert "s3cret" not in stored

    def test_projects_the_override_onto_runtime_settings(
        self, client, auth_headers, server
    ) -> None:
        _put(client, auth_headers, url=f"{SERVER}/", printer="U1", token="t")

        assert (settings.pancake_url, settings.pancake_printer) == (SERVER, "U1")

    def test_an_empty_string_falls_back_to_the_environment(
        self, client, auth_headers, server, env, monkeypatch
    ) -> None:
        monkeypatch.setattr(settings.frozen, "pancake_printer", "Env printer")
        _put(client, auth_headers, printer="Saved printer")

        response = _put(client, auth_headers, printer="")

        assert response.json()["printer"] == "Env printer"
        assert "pancake_printer" not in _overlay

    def test_the_print_profile_round_trips_and_clears(
        self, client, auth_headers, monkeypatch
    ) -> None:
        monkeypatch.setattr(settings.frozen, "pancake_process", "Env profile")

        saved = _put(client, auth_headers, process=" Fine ")
        kept = _put(client, auth_headers, printer="U1")
        saved_process = settings.pancake_process
        cleared = _put(client, auth_headers, process="")

        assert saved.json()["process"] == "Fine"
        assert kept.json()["process"] == "Fine"
        assert saved_process == "Fine"
        assert cleared.json()["process"] == "Env profile"
        assert "pancake_process" not in _overlay
        assert client.get(f"{URL}/status", headers=auth_headers).json()[
            "process"
        ] == "Env profile"

    def test_omitted_and_masked_fields_are_unchanged(
        self, client, auth_headers, db_session: Session, server
    ) -> None:
        _put(client, auth_headers, url=SERVER, token="t", import_mode="objects")

        response = _put(client, auth_headers, token="********")

        assert response.json()["import_mode"] == "objects"
        assert db_session.get(SystemConfig, 1).pancake_token == "t"

    @pytest.mark.parametrize(
        ("new_url", "kept"),
        [
            pytest.param(f"{SERVER}/base", True, id="same-origin"),
            pytest.param("http://pancake:7000", False, id="other-port"),
            pytest.param("https://pancake:6868", False, id="other-scheme"),
            pytest.param("", False, id="cleared"),
        ],
    )
    def test_the_stored_token_stays_with_its_origin(
        self, client, auth_headers, db_session: Session, new_url, kept
    ) -> None:
        with respx.mock(assert_all_called=False) as router:
            router.route().respond(200, json={"handoffs": True})
            _put(client, auth_headers, url=SERVER, token="t")

            _put(client, auth_headers, url=new_url)

        db_session.expire_all()
        assert (db_session.get(SystemConfig, 1).pancake_token == "t") is kept

    def test_never_sends_the_environment_token_to_another_origin(
        self, client, auth_headers, env
    ) -> None:
        env()

        with respx.mock:
            response = _put(client, auth_headers, url="http://elsewhere:80")

        assert response.json()["has_token"] is False
        assert response.json()["configured"] is False

    @pytest.mark.parametrize(
        "url",
        ["ftp://pancake", "pancake:6868", "http://", "http://u:p@pancake", "http://a b"],
    )
    def test_rejects_an_address_that_is_not_a_plain_http_url(
        self, client, auth_headers, url
    ) -> None:
        response = _put(client, auth_headers, url=url)

        assert response.status_code == 422
        assert response.json()["detail"] == "pancake_url_invalid"

    def test_rejects_an_unknown_field(self, client, auth_headers) -> None:
        response = _put(client, auth_headers, public_url="http://x")

        assert response.json()["detail"] == "request_validation_failed"

    def test_a_stale_editor_loses(self, client, auth_headers) -> None:
        etag = client.get(URL, headers=auth_headers).headers["ETag"]
        headers = {**auth_headers, CONDITIONAL: "conditional-v1", "If-Match": etag}
        first = _put(client, headers, printer="first")

        second = _put(client, headers, printer="second")

        assert (first.status_code, second.status_code) == (200, 412)
        assert second.json()["detail"] == "edit_conflict"
        assert client.get(URL, headers=auth_headers).json()["printer"] == "first"

    @pytest.mark.parametrize(
        ("contract", "status", "code"),
        [
            pytest.param("conditional-v1", 428, "edit_precondition_required"),
            pytest.param("conditional-v9", 400, "edit_contract_invalid"),
        ],
    )
    def test_enforces_the_edit_contract(
        self, client, auth_headers, contract, status, code
    ) -> None:
        response = _put(client, {**auth_headers, CONDITIONAL: contract}, printer="x")

        assert (response.status_code, response.json()["detail"]) == (status, code)


class TestPancakeStatus:
    def test_requires_a_login(self, client) -> None:
        assert client.get(STATUS).status_code == 401

    def test_does_not_probe_while_unconfigured(self, client, auth_headers) -> None:
        with respx.mock:
            response = client.get(STATUS, headers=auth_headers)

        assert response.json()["configured"] is False
        assert response.json()["reachable"] is None

    def test_reports_a_ready_server_to_any_user_without_secrets(
        self, client, make_user, env, server
    ) -> None:
        env()

        response = client.get(STATUS, headers=bearer(make_user("member")))

        body = response.json()
        assert (body["configured"], body["reachable"], body["error"]) == (
            True,
            True,
            None,
        )
        assert "env-token" not in response.text and "pancake:6868" not in response.text
        assert "Authorization" not in server["healthz"].calls.last.request.headers
        assert (
            server["about"].calls.last.request.headers["Authorization"]
            == "Bearer env-token"
        )

    def test_caches_the_probe(self, client, auth_headers, env, server) -> None:
        env()

        client.get(STATUS, headers=auth_headers)
        client.get(STATUS, headers=auth_headers)

        assert server["about"].call_count == 1

    @pytest.mark.parametrize(
        ("route", "answer", "code", "reachable"),
        [
            pytest.param(
                "healthz",
                httpx.ConnectError("refused"),
                "pancake_unreachable",
                False,
                id="refused",
            ),
            pytest.param(
                "healthz",
                httpx.ReadTimeout("slow"),
                "pancake_timeout",
                False,
                id="slow",
            ),
            pytest.param(
                "healthz",
                httpx.Response(302, headers={"Location": "http://evil/"}),
                "pancake_unreachable",
                False,
                id="redirect",
            ),
            pytest.param(
                "about", httpx.Response(401), "pancake_auth_failed", True, id="401"
            ),
            pytest.param(
                "about",
                httpx.Response(200, json={}),
                "pancake_handoffs_disabled",
                True,
                id="flag-off",
            ),
        ],
    )
    def test_reports_why_the_server_is_unusable(
        self, client, auth_headers, env, server, route, answer, code, reachable
    ) -> None:
        env()
        if isinstance(answer, httpx.Response):
            server[route].return_value = answer
        else:
            server[route].side_effect = answer

        body = client.get(STATUS, headers=auth_headers).json()

        assert (body["error"], body["reachable"]) == (code, reachable)
