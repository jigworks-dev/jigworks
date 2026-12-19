# Contributing to HIL Lab

Thanks for your interest in HIL Lab. Bug reports, questions, documentation fixes, new drivers
and pull requests are all welcome.

<!-- --8<-- [start:body] -->

## Reporting a problem

Open an issue at [github.com/hillab-dev/hillab/issues](https://github.com/hillab-dev/hillab/issues).
The most useful reports include:

- the HIL Lab version (`hillab --version`), your OS, and the boards and tools involved;
- what you ran, what you expected, and what happened;
- for a wrong verdict, meaning a run marked `failed` that was really the lab, or `broken` when
  it was really the code, the run id and, if you can share it, the run's directory under
  `results/runs/<id>/`.

HIL Lab keeps results on your machine and sends nothing anywhere except what you configure,
such as your forge and chat room, so nothing reaches us unless you send it. Console logs and
attachments contain whatever your firmware printed. Check them for anything
confidential before you attach them. If a report can't be public, or you've found a security
problem, contact the maintainer directly instead of opening an issue.

We'd also like to hear how setup went: how long it took to get a first hardware run passing,
where you got stuck, and which boards, drivers or plan features you had to work around.

## Setting up a development environment

HIL Lab uses [uv](https://docs.astral.sh/uv/).

```sh
uv sync --group dev
uv run pytest -n auto         # unit and integration tests, on fake boards and a fake QEMU
uv run pytest -m e2e_qemu     # real west and QEMU (needs ZEPHYR_BASE and the Zephyr SDK)
uv run ruff check . && uv run pyright
```

`-n auto` runs the tests in parallel, one worker per CPU; leave it out to debug a single test.

A pull request that changes only documentation runs the linters and the tests that check the
docs. Other changes also run the full suite on Linux. The macOS suite runs nightly, when the
dependencies change, and on every release. To run it on a pull request sooner, add the `macos`
label and push again.

Changes to the code also run the Windows suite, which covers what runs on Windows: the agent,
the drivers and the CLI's client commands. It doesn't block a merge, but it must pass for a
release. A test that needs Linux or macOS (a pty, sysfs, a Unix socket, file modes, uhubctl)
takes `@pytest.mark.posix_only`, which skips it on Windows.

You don't need any hardware to work on HIL Lab. Its tests use fake drivers (`driver: fake` in
an inventory) that keep their state in files, so tests can inject faults such as an unplugged
board, a failed flash or a silent console.

## Making a change

- Keep pull requests focused on one change, and add tests for new behaviour.
- If you change a plan, inventory or record model, regenerate the JSON Schemas with
  `python -m hillab.plan.schema`. If you change the HTTP API, also regenerate its reference
  with `python -m hillab.api.reference > docs/api.md`. A test checks that both are fresh.
- Add a line under "Unreleased" in [CHANGELOG.md](https://github.com/hillab-dev/hillab/blob/main/CHANGELOG.md) for anything a user would notice.
- New drivers, runners, providers, build systems and plug-ins can live in your own package;
  see [extending HIL Lab](https://hillab.run/docs/extending/).

### Adding a driver slot

A package can't add a slot, so a new kind of capability is a change to HIL Lab itself. Each slot
is one entry in the table in `hillab.station.drivers.slots`: its Protocol, the methods an agent
may run for it, the attribute a test reaches it by, and where the inventory names it. Adding a
slot means adding its Protocol and its entry there. A slot that a device names in the inventory
also needs its field on the inventory's device and its attribute on the node.

## Documentation

The site at [hillab.run/docs](https://hillab.run/docs/) is built with MkDocs from `docs/`. To preview it:

```sh
uv run --group docs mkdocs serve
```

The landing page at the root of hillab.run is plain HTML and CSS in `website/`. To preview the
whole site as it's published:

```sh
uv run --group docs mkdocs build && python website/build.py && python -m http.server -d site
```

The docs name only commands and drivers that exist; `tests/unit/test_docs_claims.py` checks
this.

## Design

The web UI, the static report, the docs site and the logo follow the design language in
[DESIGN.md](https://github.com/hillab-dev/hillab/blob/main/DESIGN.md). Its tokens are in
`design/tokens.css`, and `design/specimen.html` renders all of them. Check changes with
`npx @google/design.md lint DESIGN.md`.

The repository also keeps design notes on the reasoning behind larger choices.

<!-- --8<-- [end:body] -->

They are in [`notes/`](notes), and the source code cites them as "decision 00NN".

## License

By contributing, you agree that your contributions are licensed under the
[Apache-2.0 license](LICENSE).
