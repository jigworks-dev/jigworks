"""The environment builds and tests run with (M4).

* **Every run** loses the daemon's own secrets: the variables ``config.yaml`` reads with
  ``env:NAME`` (forge tokens, chat URLs, webhook secrets) and ``JIGWORKS_INDEX_URL``, which can
  hold a database password. No test needs them.
* **Untrusted and approved runs** (fork PRs) get only an allowlist: locale, paths, Jigworks'
  own settings and the toolchain variables Zephyr, ESP-IDF and the SDKs read, plus
  ``trust.env_allow``; then anything named like a secret (``*TOKEN*``, ``*SECRET*``,
  ``*PASSWORD*``, ``*_KEY``, ...) is dropped even if a pattern allowed it.

This keeps secrets out of the process environment; it is not a sandbox. Untrusted code still
runs as the daemon's user and can read files that user can read (docs/security.md).
"""

from __future__ import annotations

import fnmatch
import os
import re
from collections.abc import Mapping

from jigworks.home import Config

UNTRUSTED_ALLOW = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "LANG",
    "LANGUAGE",
    "LC_*",
    "TERM",
    "TZ",
    "TMPDIR",
    "PWD",
    "PYTHONPATH",
    "PYTHONHOME",
    "VIRTUAL_ENV",
    "ZEPHYR_*",
    "GNUARMEMB_TOOLCHAIN_PATH",
    "XTENSA_*",
    "ESPRESSIF_TOOLCHAIN_PATH",
    "IDF_*",
    "CCACHE_*",
    "CMAKE_*",
    "JIGWORKS_*",
)
SECRET_LIKE = re.compile(r"TOKEN|SECRET|PASSW|CREDENTIAL|_KEY$|^KEY$|AUTH", re.IGNORECASE)


def secret_names(config: Config) -> set[str]:
    """Environment variables ``config.yaml`` reads secrets from."""
    values: list[str | None] = []
    for r in config.repos:
        values.append(r.webhook_secret)
        if r.forge is not None:
            values.append(r.forge.token)
    for n in config.notify:
        values += [n.url, n.token]
    names = {v[4:] for v in values if v and v.startswith("env:")}
    return names | {"JIGWORKS_INDEX_URL"}


def run_env(
    config: Config, *, trusted: bool, base: Mapping[str, str] | None = None
) -> dict[str, str]:
    env = dict(os.environ if base is None else base)
    drop = secret_names(config)
    if trusted:
        return {k: v for k, v in env.items() if k not in drop}
    allow = (*UNTRUSTED_ALLOW, *config.trust.env_allow)
    return {
        k: v
        for k, v in env.items()
        if k not in drop
        and any(fnmatch.fnmatchcase(k, p) for p in allow)
        and not SECRET_LIKE.search(k)
    }
