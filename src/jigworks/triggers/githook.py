"""A ``post-receive`` hook for a bare repo: each pushed branch or tag becomes ``jigworks enqueue``."""

from __future__ import annotations

import shlex
import sys
from pathlib import Path

TEMPLATE = """#!/bin/sh
# Installed by `jigworks githook`. Enqueues a Jigworks run for every pushed branch or tag.
JIGWORKS={jigworks}
HOME_OPT={home_opt}
REPO="$(cd "$(dirname "$0")/.." && pwd)"
while read old new ref; do
  [ "$new" = "0000000000000000000000000000000000000000" ] && continue
  case "$ref" in
    refs/heads/*) event=push ;;
    refs/tags/*) event=tag ;;
    *) continue ;;
  esac
  "$JIGWORKS" enqueue $HOME_OPT --event "$event" --priority pr "$REPO" "$new" >/dev/null 2>&1 \\
    || echo "jigworks: could not enqueue $ref (is the daemon running?)" >&2
done
"""


def render(home: Path | None = None) -> str:
    jigworks = (
        Path(sys.argv[0]).resolve() if Path(sys.argv[0]).name == "jigworks" else Path("jigworks")
    )
    home_opt = f"--home {shlex.quote(str(home))}" if home else ""
    return TEMPLATE.format(jigworks=shlex.quote(str(jigworks)), home_opt=shlex.quote(home_opt))


def install(bare_repo: Path, home: Path | None = None) -> Path:
    hooks = bare_repo / "hooks" if (bare_repo / "hooks").exists() else bare_repo / ".git" / "hooks"
    hooks.mkdir(parents=True, exist_ok=True)
    path = hooks / "post-receive"
    path.write_text(render(home))
    path.chmod(0o755)
    return path
