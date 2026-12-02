"""Find external tools: on PATH, or next to Jigworks's own Python (a venv's bin/, where pip puts
west, esptool and pyocd even when the venv isn't activated)."""

from __future__ import annotations

import os
import shutil
import sys


def which(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    return shutil.which(name, path=os.path.dirname(sys.executable))


def tool(name: str) -> str:
    """The path to ``name`` if it can be found, else ``name`` (so errors still name the tool)."""
    return which(name) or name
