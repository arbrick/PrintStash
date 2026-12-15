"""A file queued again after a cancel starts, although the printer still says cancelled."""

import pytest

from app.main import app
from app.modules.printing import printer_hub as printer_hub_module
from app.modules.printing.printer_jobs import dispatch_next
from app.modules.printing.printer_provider import get_provider_client
from app.modules.storage.storage_backend.runtime import get_backend
from tests.factories import a_gcode_artifact, build_printer
from tests.fakes.mock_printer import create_app
from tests.fakes.server import start_server

QUEUE = "/api/v1/fleet/queue"


def provider_for(printer):
    return get_provider_client(printer, registry=app.state.printer_provider_registry)


@pytest.fixture
def klipper(e2e_db):
    controller, _ = create_app(print_seconds=90)
    server = start_server(controller)
    try:
        yield build_printer(e2e_db, moonraker_url=server.base_url)
    finally:
        server.stop()


@pytest.mark.asyncio
class TestRequeueAfterCancel:
    async def test_the_new_job_starts_despite_the_stale_cancelled_report(
        self, api, superuser_headers, e2e_db, klipper, monkeypatch
    ) -> None:
        # Real polls arrive seconds apart; do not coalesce the ones sent here.
        monkeypatch.setattr(printer_hub_module, "_JOB_PROGRESS_WRITE_INTERVAL_S", 0.0)
        api.headers.update(superuser_headers)
        device = provider_for(klipper)
        revision = a_gcode_artifact(e2e_db, "again", dispatchable=True)
        get_backend().write_bytes(b";TIME:90\nG4 P30000\n", revision.path)

        async def poll() -> str:
            status = (await device.query_status())["result"]["status"]
            await app.state.printer_hub._handle_status(klipper.id, status)
            return status["print_stats"]["state"]

        async def enqueue() -> dict:
            response = await api.post(
                QUEUE,
                json={
                    "file_id": revision.id,
                    "strategy": "manual",
                    "printer_id": klipper.id,
                },
            )
            assert response.status_code == 201, response.text
            return response.json()

        async def state_of(job: dict) -> str:
            rows = (await api.get(QUEUE)).json()
            return next(r for r in rows if r["id"] == job["id"])["state"]

        await poll()
        first = await enqueue()
        assert await dispatch_next(provider_for) == first["id"]
        assert await poll() == "printing"
        await device.cancel()
        assert await poll() == "cancelled"
        assert await state_of(first) == "cancelled"

        second = await enqueue()
        assert second["remote_filename"] == first["remote_filename"]
        assert await poll() == "cancelled"
        assert await state_of(second) == "queued"

        assert await dispatch_next(provider_for) == second["id"]
        assert await state_of(second) == "started"
