"""git notes adapter: a run summary on ``refs/notes/jigworks``, so status travels with the repo."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from jigworks.records.models import RunRecord

NOTES_REF = "jigworks"


def summary(run: RunRecord) -> str:
    counts: dict[str, int] = {}
    for j in run.jobs:
        counts[j.status] = counts.get(j.status, 0) + 1
    lines = [
        f"jigworks {run.outcome}: run {run.run_id} ({run.event})",
        "jobs: " + ", ".join(f"{v} {k}" for k, v in sorted(counts.items())),
    ]
    lines += [f"gate {g.id}: {g.result}" for g in run.gates]
    return "\n".join(lines) + "\n"


def publish(repo: Path, run: RunRecord) -> bool:
    """Add (or replace) this commit's note. False when there's no commit to annotate."""
    if not run.commit or not (repo / ".git").exists():
        return False
    # Notes are commits on refs/notes/jigworks; write them as Jigworks so hosts without a git
    # identity (CI runners, bench hosts) can still publish.
    ident = {
        "GIT_AUTHOR_NAME": "Jigworks",
        "GIT_AUTHOR_EMAIL": "jigworks@localhost",
        "GIT_COMMITTER_NAME": "Jigworks",
        "GIT_COMMITTER_EMAIL": "jigworks@localhost",
    }
    subprocess.run(
        ["git", "notes", f"--ref={NOTES_REF}", "add", "-f", "-m", summary(run), run.commit],
        env={**os.environ, **ident},
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return True
