"""Server-to-server calls to PancakeSlicer: the capability probe and file handoffs.

Redirects are never followed and failures carry stable codes only, so neither
the token nor the internal address reaches a client.
"""

import hashlib
import json
import re
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from app.core.config import PancakeImportMode
from app.core.errors import ErrorKind, OperationError
from app.core.time import ensure_utc, utcnow

SOURCE_MODEL_SUFFIXES = (".stl", ".3mf", ".obj", ".step", ".stp")
PROBE_TIMEOUT_S = 3.0
PROBE_TTL_S = 15.0
_HANDOFF_TIMEOUT = httpx.Timeout(120.0, connect=5.0)
_HANDOFF_ID = re.compile(r"[0-9a-f]{32}")
_OPEN_URL = re.compile(r"https?://[^\s]+")


@dataclass(frozen=True)
class ProbeResult:
    error: str | None
    checked_at: datetime

    @property
    def status_error(self) -> str | None:
        """The status contract has no `pancake_rejected`; a redirect reads as unreachable."""
        return "pancake_unreachable" if self.error == "pancake_rejected" else self.error

    @property
    def reachable(self) -> bool:
        return self.status_error not in {"pancake_unreachable", "pancake_timeout"}


@dataclass(frozen=True)
class Handoff:
    id: str
    open_url: str
    expires: str | None


_probes: dict[tuple[str, str], tuple[float, ProbeResult]] = {}


def reset_probe_cache() -> None:
    _probes.clear()


def _client(timeout: httpx.Timeout | float) -> httpx.Client:
    return httpx.Client(timeout=timeout, follow_redirects=False, trust_env=False)


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _probe_error(url: str, token: str) -> str | None:
    try:
        with _client(PROBE_TIMEOUT_S) as client:
            health = client.get(f"{url}/api/healthz")
            if health.is_redirect:
                return "pancake_rejected"
            if health.status_code != 200:
                return "pancake_unreachable"
            about = client.get(f"{url}/api/about", headers=_bearer(token))
        if about.is_redirect:
            return "pancake_rejected"
        if about.status_code in {401, 403}:
            return "pancake_auth_failed"
        if about.status_code != 200:
            return "pancake_unreachable"
        body = about.json()
    except httpx.TimeoutException:
        return "pancake_timeout"
    except httpx.HTTPError, httpx.InvalidURL, ValueError:
        return "pancake_unreachable"
    if not isinstance(body, dict) or body.get("handoffs") is not True:
        return "pancake_handoffs_disabled"
    return None


def probe(url: str, token: str) -> ProbeResult:
    key = (url, hashlib.sha256(token.encode()).hexdigest())
    cached = _probes.get(key)
    if cached is not None and time.monotonic() - cached[0] < PROBE_TTL_S:
        return cached[1]
    result = ProbeResult(_probe_error(url, token), ensure_utc(utcnow()))
    _probes.clear()
    _probes[key] = (time.monotonic(), result)
    return result


def failure(code: str) -> OperationError:
    kind = ErrorKind.TIMEOUT if code == "pancake_timeout" else ErrorKind.UPSTREAM
    return OperationError(code, kind=kind)


def model_page_url(public_url: str, model_id: int) -> str | None:
    """The browser link back to a Model, only from an explicit safe operator URL."""
    base = public_url.strip().rstrip("/")
    try:
        parts = urlsplit(base)
    except ValueError:
        return None
    if (
        parts.scheme not in {"http", "https"}
        or not parts.hostname
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
        or any(char.isspace() or ord(char) < 32 for char in base)
    ):
        return None
    url = f"{base}/models/{model_id}"
    return url if len(url) <= 2048 else None


def handoff_meta(
    *,
    model_id: int,
    file_id: int,
    model_name: str,
    public_url: str,
    import_mode: PancakeImportMode,
    printer: str | None,
    process: str | None = None,
    new_project: bool,
    username: str,
) -> dict:
    source: dict[str, str] = {"app": "printstash"}
    if model_name:
        source["label"] = model_name[:200]
    url = model_page_url(public_url, model_id)
    if url:
        source["url"] = url
    options: dict[str, object] = {"mode": import_mode.value, "new_project": new_project}
    if printer:
        options["printer"] = printer
    if process:
        options["process"] = process
    return {
        "version": 1,
        "source": source,
        "ref": {"model_id": model_id, "file_id": file_id},
        "import": options,
        "return": {"destination": "printstash"},
        "actor": {"user_hint": username[:200]},
    }


def create_handoff(
    url: str, token: str, *, path: Path, filename: str, meta: dict
) -> Handoff:
    try:
        with _client(_HANDOFF_TIMEOUT) as client, path.open("rb") as content:
            response = client.post(
                f"{url}/api/v1/handoffs",
                headers=_bearer(token),
                files={
                    "file": (filename, content, "application/octet-stream"),
                    "meta": (None, json.dumps(meta), "application/json"),
                },
            )
    except httpx.TimeoutException as exc:
        raise failure("pancake_timeout") from exc
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        raise failure("pancake_unreachable") from exc
    if response.status_code in {401, 403}:
        raise failure("pancake_auth_failed")
    if response.status_code not in {200, 201}:
        raise failure("pancake_rejected")
    try:
        body = response.json()
        handoff_id, open_url = body["id"], body["open_url"]
        expires = body.get("expires")
    except (ValueError, KeyError, TypeError) as exc:
        raise failure("pancake_rejected") from exc
    if (
        not isinstance(handoff_id, str)
        or not _HANDOFF_ID.fullmatch(handoff_id)
        or not isinstance(open_url, str)
        or not _OPEN_URL.fullmatch(open_url)
        or not (expires is None or isinstance(expires, str))
    ):
        raise failure("pancake_rejected")
    return Handoff(handoff_id, open_url, expires)
