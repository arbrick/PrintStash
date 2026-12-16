"""E2E: a library file travels to PancakeSlicer over a real socket.

An admin saves the connection, then opens a stored model; the fake receives the
bytes and lineage and its browser link comes back to the caller.
"""

from __future__ import annotations

import json

import pytest
from fastapi import FastAPI, Form, Request, UploadFile

from app.db.models import FileType
from app.modules.printing import pancake
from app.modules.storage.storage_backend.runtime import get_backend
from tests.factories import build_model, build_stored_file
from tests.fakes.server import start_server

HANDOFF_ID = "f" * 32


@pytest.fixture
def fake_pancake():
    app = FastAPI()
    received: list[dict] = []

    @app.get("/api/healthz")
    def healthz() -> dict:
        return {}

    @app.get("/api/about")
    def about() -> dict:
        return {"handoffs": True}

    @app.post("/api/v1/handoffs", status_code=201)
    async def create(request: Request, file: UploadFile, meta: str = Form()) -> dict:
        received.append(
            {
                "name": file.filename,
                "bytes": await file.read(),
                "meta": json.loads(meta),
                "auth": request.headers["authorization"],
            }
        )
        return {"id": HANDOFF_ID, "open_url": f"http://slicer/?handoff={HANDOFF_ID}"}

    pancake.reset_probe_cache()
    server = start_server(app)
    try:
        yield server.base_url, received
    finally:
        server.stop()


class TestOpenInPancake:
    @pytest.mark.asyncio
    async def test_opens_a_library_file_in_pancake(
        self, api, e2e_db, superuser_headers, fake_pancake
    ) -> None:
        url, received = fake_pancake
        model = build_model(e2e_db, "Cube")
        file = build_stored_file(
            e2e_db,
            get_backend(),
            model,
            filename="cube.stl",
            file_type=FileType.STL,
            data=b"solid cube",
        )
        saved = await api.put(
            "/api/v1/integrations/pancake",
            headers=superuser_headers,
            json={"url": url, "token": "e2e-token"},
        )

        response = await api.post(
            f"/api/v1/files/{file.id}/open-in-pancake", headers=superuser_headers
        )

        assert saved.json()["error"] is None
        assert response.json()["open_url"] == f"http://slicer/?handoff={HANDOFF_ID}"
        assert received[0]["bytes"] == b"solid cube"
        assert received[0]["auth"] == "Bearer e2e-token"
        assert received[0]["meta"]["ref"] == {"model_id": model.id, "file_id": file.id}
