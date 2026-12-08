from __future__ import annotations

from pathlib import Path

from jigworks.plan.schema import SCHEMAS, render

SCHEMA_DIR = Path(__file__).parents[2] / "schemas"


def test_committed_schemas_are_fresh():
    stale = [
        name
        for name, model in SCHEMAS.items()
        if not (SCHEMA_DIR / name).exists()
        or (SCHEMA_DIR / name).read_text() != render(model, name)
    ]
    assert not stale, f"regenerate with: python -m jigworks.plan.schema  (stale: {stale})"


def test_committed_openapi_is_fresh():
    from jigworks.api.app import openapi_document

    assert (SCHEMA_DIR / "openapi.json").read_text() == openapi_document(), (
        "regenerate with: python -m jigworks.plan.schema"
    )


def test_api_reference_is_fresh():
    from jigworks.api.reference import api_reference

    docs = Path(__file__).parents[2] / "docs" / "api.md"
    assert docs.read_text() == api_reference(), (
        "regenerate with: python -m jigworks.api.reference > docs/api.md"
    )
