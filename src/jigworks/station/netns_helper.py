#!/usr/bin/python3 -I
"""jigworks-netns: hold a user and network namespace for one simulated topology (D30).

``jigworks-netns hold`` creates a user namespace (the caller's uid and gid mapped to root) and a
network namespace in it, prints ``ready <pid>``, and waits until its stdin closes. Jigworks then
enters the namespace (``nsenter --target <pid> --user --net``) to build the topology's network
(a bridge, a TAP per node, ``tc netem`` impairments) and to run the nodes. Nothing leaves the
namespace: no host interface is touched, and it disappears with its last process.

This file is deliberately small and uses only the standard library: on Ubuntu (24.04 on), which
restricts unprivileged user namespaces, an AppArmor profile lets this one file create them
(``sudo jigworks netns install`` copies it to /usr/local/libexec/jigworks/ with the profile).
Elsewhere Jigworks runs it from the package as is.
"""

from __future__ import annotations

import os
import sys


def _write(path: str, text: str) -> None:
    with open(path, "w") as f:
        f.write(text)


def hold() -> int:
    uid, gid = os.getuid(), os.getgid()
    try:
        os.unshare(os.CLONE_NEWUSER | os.CLONE_NEWNET)  # type: ignore[attr-defined]
        _write("/proc/self/setgroups", "deny")
        _write("/proc/self/uid_map", f"0 {uid} 1")
        _write("/proc/self/gid_map", f"0 {gid} 1")
    except (AttributeError, OSError) as e:
        print(f"error {type(e).__name__}: {e}", flush=True)
        return 1
    print(f"ready {os.getpid()}", flush=True)
    sys.stdin.read()  # until Jigworks closes it (or dies)
    return 0


def main(argv: list[str]) -> int:
    if argv == ["hold"]:
        return hold()
    if argv == ["--version"]:
        print("jigworks-netns 1")
        return 0
    print("usage: jigworks-netns hold", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
