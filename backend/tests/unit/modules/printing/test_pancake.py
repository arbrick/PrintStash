"""The handoff meta sent to Pancake matches the frozen contract.

The committed goldens are checked by the integration contract validator.
"""

from __future__ import annotations

import json

import pytest
from jsonschema import Draft202012Validator

from app.core.config import PancakeImportMode
from app.modules.printing import pancake
from tests.paths import FIXTURES_DIR, TESTS_DIR

SCHEMA = json.loads(
    (FIXTURES_DIR / "contracts" / "handoff-meta.v1.schema.json").read_text()
)


def _meta(**overrides):
    values = dict(
        model_id=12,
        file_id=34,
        model_name="Bracket",
        public_url="http://printstash.lan:3000",
        import_mode=PancakeImportMode.OBJECTS,
        printer="Snapmaker U1 (0.4 nozzle)",
        new_project=False,
        username="alex",
    )
    return pancake.handoff_meta(**(values | overrides))


class TestHandoffMeta:
    @pytest.mark.parametrize(
        ("label", "overrides"),
        [
            pytest.param("library", {}, id="full"),
            pytest.param(
                "process", {"process": "0.20mm Standard @Snapmaker U1"}, id="process"
            ),
            pytest.param(
                "minimal",
                {
                    "public_url": "",
                    "printer": None,
                    "import_mode": PancakeImportMode.ASK,
                },
                id="minimal",
            ),
        ],
    )
    def test_meta_matches_the_golden_sample(self, label, overrides) -> None:
        golden = (
            TESTS_DIR / "testdata" / "contract-out" / f"handoff-meta.v1.{label}.json"
        )

        meta = _meta(**overrides)

        Draft202012Validator(SCHEMA).validate(meta)
        assert meta == json.loads(golden.read_text())

    def test_meta_truncates_long_names_to_the_contract_limit(
        self,
    ) -> None:
        meta = _meta(model_name="m" * 300, username="u" * 300)

        Draft202012Validator(SCHEMA).validate(meta)
        assert len(meta["source"]["label"]) == 200


class TestModelPageUrl:
    @pytest.mark.parametrize(
        "public_url",
        ["", "ftp://x", "http://u:p@x", "http://x?a=1", "http://a b", "x" * 3000],
    )
    def test_omits_the_back_link_for_an_unsafe_public_url(self, public_url) -> None:
        assert pancake.model_page_url(public_url, 1) is None
