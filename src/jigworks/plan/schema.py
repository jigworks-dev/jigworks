"""Generate the published JSON Schemas from the Pydantic models.

Run ``python -m jigworks.plan.schema [outdir]``; a test fails if ``schemas/`` is stale.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from pydantic import BaseModel

from jigworks.home import Config
from jigworks.plan.compile import JobGraph
from jigworks.plan.models import Plan
from jigworks.records.models import Provenance, RunRecord, TestRecord
from jigworks.station.inventory import InventoryFile

SCHEMAS: dict[str, type[BaseModel]] = {
    "plan.schema.json": Plan,
    "inventory.schema.json": InventoryFile,
    "record.schema.json": TestRecord,
    "run.schema.json": RunRecord,
    "provenance.schema.json": Provenance,
    "jobgraph.schema.json": JobGraph,
    "config.schema.json": Config,
}


def render(model: type[BaseModel], name: str) -> str:
    schema = model.model_json_schema(by_alias=True)
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": f"https://jigworks.dev/schemas/v1/{name}",
        **schema,
    }
    return json.dumps(schema, indent=2, sort_keys=True) + "\n"


def export(outdir: Path) -> list[Path]:
    outdir.mkdir(parents=True, exist_ok=True)
    written = []
    for name, model in SCHEMAS.items():
        p = outdir / name
        p.write_text(render(model, name))
        written.append(p)
    from jigworks.api.app import openapi_document

    p = outdir / "openapi.json"
    p.write_text(openapi_document())
    written.append(p)
    return written


if __name__ == "__main__":
    for p in export(Path(sys.argv[1] if len(sys.argv) > 1 else "schemas")):
        print(p)
