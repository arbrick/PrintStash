"""Orca intake accepts only bounded, internally consistent native context.

The hook is an untrusted client. These pure contract tests keep malformed source
identity out of the database path before exact, permission-aware resolution runs.
"""

from __future__ import annotations

import hashlib
import json

import pytest

from app.modules.ingestion import orca
from app.schemas.orca import OrcaNativeContext, OrcaNativeContextV2
from tests.paths import FIXTURES_DIR, TESTS_DIR

EXAMPLES = FIXTURES_DIR / "orca_native_context"
VALID = sorted(
    p for p in EXAMPLES.glob("*.json") if not p.name.endswith(".invalid.json")
)
INVALID = sorted(EXAMPLES.glob("*.invalid.json"))
GOLDEN = sorted((TESTS_DIR / "testdata" / "contract-out").glob("orca-*.json"))
REF_RULE = {"v2-ref-partial.invalid.json", "v2-ref-zero.invalid.json"}


@pytest.fixture
def native_payload() -> dict:
    return {
        "version": 1,
        "classification": "single_object",
        "source": {
            "filename": "bracket.stl",
            "object_count": 1,
            "object_labels": [
                {"name": "bracket.stl", "object_id": "0", "copy_index": 0}
            ],
        },
        "slicer": {},
        "printer": {},
        "filaments": [],
        "process": {},
        "print_stats": {},
        "field_sources": {"source.filename": "gcode_object_label"},
    }


class TestParseNativeContext:
    def test_treats_an_empty_field_as_legacy_intake(self) -> None:
        assert orca.parse_native_context("  ") is None

    def test_rejects_an_oversized_context(self) -> None:
        with pytest.raises(
            orca.OrcaContextError, match="orca_native_context_too_large"
        ):
            orca.parse_native_context("x" * (64 * 1024 + 1))

    def test_rejects_an_invalid_contract(self) -> None:
        with pytest.raises(orca.OrcaContextError, match="orca_native_context_invalid"):
            orca.parse_native_context('{"version": 2}')

    @pytest.mark.parametrize("path", VALID + GOLDEN, ids=lambda p: p.name)
    def test_accepts_a_contract_example(self, path) -> None:
        raw = path.read_text()

        context = orca.parse_native_context(raw)

        version = json.loads(raw)["version"]
        assert type(context) is {1: OrcaNativeContext, 2: OrcaNativeContextV2}[version]

    @pytest.mark.parametrize("path", INVALID, ids=lambda p: p.name)
    def test_rejects_a_contract_counterexample(self, path) -> None:
        code = (
            "orca_source_ref_invalid"
            if path.name in REF_RULE
            else "orca_native_context_invalid"
        )

        with pytest.raises(orca.OrcaContextError, match=code):
            orca.parse_native_context(path.read_text())

    def test_rejects_an_oversized_v2_context(self, native_payload: dict) -> None:
        native_payload["version"] = 2
        native_payload["ref"] = {f"k{i}": "x" * 256 for i in range(16)}
        native_payload["field_sources"] = {f"f{i}": "x" * 600 for i in range(128)}

        with pytest.raises(
            orca.OrcaContextError, match="orca_native_context_too_large"
        ):
            orca.parse_native_context(json.dumps(native_payload))

    def test_rejects_multi_object_labels_disguised_as_single(
        self, native_payload: dict
    ) -> None:
        native_payload["source"]["object_labels"].append(
            {"name": "stand.stl", "object_id": "1", "copy_index": 0}
        )

        with pytest.raises(orca.OrcaContextError, match="orca_native_context_invalid"):
            orca.parse_native_context(json.dumps(native_payload))


class TestNormalizedSourceFilename:
    def test_reduces_a_client_path_to_its_exact_basename(self) -> None:
        assert (
            orca.normalized_source_filename(r'"C:\\Models\\bracket.stl"')
            == "bracket.stl"
        )

    def test_rejects_a_path_without_a_filename(self) -> None:
        with pytest.raises(orca.OrcaContextError, match="orca_source_filename_invalid"):
            orca.normalized_source_filename("..")


class TestStoredContext:
    def test_preserves_which_optional_fields_the_hook_supplied(
        self, native_payload: dict
    ) -> None:
        context = orca.parse_native_context(json.dumps(native_payload))

        stored = orca.stored_context(context)

        assert stored == native_payload


class TestIngestionKey:
    def test_is_stable_for_identical_input(self, native_payload: dict) -> None:
        context = orca.parse_native_context(json.dumps(native_payload))
        assert context is not None

        first = orca.ingestion_key(7, "a" * 64, context)
        second = orca.ingestion_key(7, "a" * 64, context)

        assert first == second

    @pytest.mark.parametrize(
        "extra",
        [
            pytest.param({"requested_action": "print"}, id="action"),
            pytest.param({"submitter": {"app": "library-app"}}, id="submitter"),
        ],
    )
    def test_ignores_sender_intent_in_a_v2_identity(
        self, native_payload: dict, extra: dict
    ) -> None:
        native_payload["version"] = 2
        plain = orca.parse_native_context(json.dumps(native_payload))
        labelled = orca.parse_native_context(json.dumps({**native_payload, **extra}))

        assert orca.ingestion_key(7, "a" * 64, plain) == orca.ingestion_key(
            7, "a" * 64, labelled
        )

    def test_derives_the_v2_key_from_the_documented_parts(
        self, native_payload: dict
    ) -> None:
        native_payload["version"] = 2
        context = orca.parse_native_context(json.dumps(native_payload))
        canonical = json.dumps(
            context.model_dump(mode="json", exclude={"requested_action", "submitter"}),
            sort_keys=True,
            separators=(",", ":"),
        )

        key = orca.ingestion_key(7, "A" * 64, context)

        expected = f"orca-v2:7:{'a' * 64}:{canonical}"
        assert key == hashlib.sha256(expected.encode()).hexdigest()

    def test_rejects_noncanonical_hex(self, native_payload: dict) -> None:
        context = orca.parse_native_context(json.dumps(native_payload))
        assert context is not None

        with pytest.raises(orca.OrcaContextError, match="orca_submission_id_invalid"):
            orca.ingestion_key(7, " " + "a" * 62 + " ", context)
