"""``AttemptSpec``: everything a test attempt needs, passed from the scheduler to the test process."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class AttemptSpec(BaseModel):
    run_id: str
    job_id: str
    job_key: str
    attempt: int
    attempt_dir: str
    results_root: str
    plan_root: str
    plan_name: str
    test: dict[str, Any]  # the plan's Test model, dumped
    variant: str
    provider: str
    target: str | None = None
    artifact: str | None = None
    artifact_files: dict[str, str] = Field(default_factory=dict)
    build_dir: str | None = None
    qemu_command: list[str] | None = None
    station_id: str | None = None
    inventory: list[str] = Field(default_factory=list)  # inventory sources
    timeout_s: float = 600
    env: dict[str, str] = Field(default_factory=dict)
    environment: dict[str, Any] = Field(default_factory=dict)
    seed: int | None = None
    work_dir: str | None = None
