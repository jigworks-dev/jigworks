"""A fake ``docker``: runs what a container would run on the host itself, so tests of
container runtimes need no engine. ``run``/``exec`` honour ``-w`` and ``-e NAME`` (the value
from the client's environment, as the real engine takes it); ``run -d ... sleep infinity``
starts a "container" (a sleeping process) that ``rm -f`` kills and ``ps --filter label=``
lists. ``build`` keeps its last Dockerfile (``Dockerfile.last``); an image's USER comes from
``users.json``. Every call is appended to ``calls.jsonl`` beside the script."""

from __future__ import annotations

import json
import sys
from pathlib import Path

SCRIPT = r"""#!{py}
import json, os, signal, subprocess, sys
from pathlib import Path
STATE = Path({state!r})
STATE.mkdir(parents=True, exist_ok=True)
args = sys.argv[1:]
with (STATE / "calls.jsonl").open("a") as f:
    f.write(json.dumps(args) + "\n")
cmd, rest = args[0], args[1:]

def parse(rest, takes_image):
    opts = {{"labels": {{}}, "env": [], "cwd": None, "name": None, "detach": False}}
    i = 0
    while i < len(rest):
        a = rest[i]
        if a in ("--rm", "-i", "--init"):
            pass
        elif a == "-d":
            opts["detach"] = True
        elif a in ("-v", "--cap-add", "--device", "--user", "--entrypoint", "--name", "--label",
                   "-e", "-w"):
            v = rest[i + 1]
            i += 1
            if a == "--name": opts["name"] = v
            elif a == "--label": k, _, val = v.partition("="); opts["labels"][k] = val
            elif a == "-e": opts["env"].append(v)
            elif a == "-w": opts["cwd"] = v
            elif a == "--entrypoint": opts["entrypoint"] = v
        else:
            break
        i += 1
    return opts, rest[i:]

def child_env(opts):
    env = dict(os.environ)
    for e in opts["env"]:
        if "=" in e:
            k, _, v = e.partition("="); env[k] = v
    return env

if cmd == "run":
    opts, tail = parse(rest, True)
    image, argv = tail[0], tail[1:]
    if opts.get("entrypoint"):
        argv = [opts["entrypoint"], *argv]
    if opts["detach"]:
        p = subprocess.Popen(argv, start_new_session=True, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        (STATE / f"{{opts['name']}}.json").write_text(
            json.dumps({{"pid": p.pid, "labels": opts["labels"], "image": image}}))
        print(opts["name"])
        sys.exit(0)
    if opts["cwd"]:
        os.chdir(opts["cwd"])
    os.execvpe(argv[0], argv, child_env(opts))
elif cmd == "exec":
    opts, tail = parse(rest, False)
    name, argv = tail[0], tail[1:]
    if not (STATE / f"{{name}}.json").exists():
        print(f"Error: No such container: {{name}}", file=sys.stderr); sys.exit(1)
    # Like Docker's client, not the process itself: what it starts isn't the caller's child
    # (so exits are reaped here, not left as zombies the caller's `kill -0` sees alive for a
    # whole grace period), and killing the client doesn't reach it.
    p = subprocess.Popen(argv, env=child_env(opts), cwd=opts["cwd"] or None,
                         start_new_session=True)
    with (STATE / f"{{name}}.execs").open("a") as f:
        f.write(f"{{p.pid}}\n")  # rm -f kills them with the container, as Docker's does
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: sys.exit(143))
    sys.exit(p.wait())
elif cmd == "rm":
    name = rest[-1]
    f = STATE / f"{{name}}.json"
    if not f.exists():
        sys.exit(0)  # Docker 29: rm -f of a missing container says nothing and succeeds
    execs = STATE / f"{{name}}.execs"
    pids = [json.loads(f.read_text())["pid"]]
    if execs.exists():
        pids += [int(x) for x in execs.read_text().split()]
        execs.unlink()
    for pid in pids:
        try:
            os.killpg(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    f.unlink()
    print(name)
elif cmd == "build":
    tag, ctx = rest[rest.index("-t") + 1], rest[-1]
    images = STATE / "images.json"
    known = json.loads(images.read_text()) if images.exists() else {{}}
    import hashlib
    digest = hashlib.sha256(
        b"".join(p.read_bytes() for p in sorted(Path(ctx).iterdir()) if p.is_file())
    ).hexdigest()
    known[tag] = "sha256:" + digest
    images.write_text(json.dumps(known))
    (STATE / "Dockerfile.last").write_text((Path(ctx) / "Dockerfile").read_text())
    print(known[tag])
elif cmd == "pull":
    pass
elif cmd == "tag":
    pass
elif cmd == "image" and rest[0] == "inspect" and "{{{{.Config.User}}}}" in rest:
    users = STATE / "users.json"  # an image's USER, as a test sets it; default root ("")
    print((json.loads(users.read_text()) if users.exists() else {{}}).get(rest[-1], ""))
elif cmd == "image" and rest[0] == "inspect":
    images = STATE / "images.json"
    known = json.loads(images.read_text()) if images.exists() else {{}}
    if rest[-1] not in known:
        print(f"Error: No such image: {{rest[-1]}}", file=sys.stderr); sys.exit(1)
    print(known[rest[-1]])
elif cmd == "ps":
    import re
    want = [a.removeprefix("label=").partition("=") for a in rest if a.startswith("label=")]
    fmt = rest[rest.index("--format") + 1] if "--format" in rest else "{{{{.Names}}}}"
    for f in sorted(STATE.glob("*.json")):
        labels = json.loads(f.read_text())["labels"]
        if all(k in labels and (not eq or labels[k] == v) for k, eq, v in want):
            line = fmt.replace("{{{{.Names}}}}", f.stem)
            line = re.sub(r'\{{\{{\.Label "([^"]+)"\}}\}}', lambda m: labels.get(m.group(1), ""), line)
            print(line.replace("\\t", "\t"))
else:
    print(f"fake engine: {{cmd}} not supported", file=sys.stderr); sys.exit(2)
"""


def install(bin_dir: Path, name: str = "docker") -> Path:
    """Write the fake engine as ``bin_dir/name``; its state (and call log) is beside it."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    exe = bin_dir / name
    exe.write_text(SCRIPT.format(py=sys.executable, state=str(bin_dir / f"{name}-state")))
    exe.chmod(0o755)
    return exe


def calls(exe: Path) -> list[list[str]]:
    log = exe.parent / f"{exe.name}-state" / "calls.jsonl"
    return [json.loads(ln) for ln in log.read_text().splitlines()] if log.exists() else []
