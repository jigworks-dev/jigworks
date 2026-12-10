"""Static HTML report: runs, tests (history, measurements, attachments), stations, a timeline,
size trends.

Reads only the records and the index, never workers or stations.
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape

from jigworks.home import Config, Home
from jigworks.records.index import Index
from jigworks.records.models import MeasurementRecord, RunRecord, TestRecord
from jigworks.records.writer import ResultsTree
from jigworks.report.history import history_rows, timeline
from jigworks.report.summary import (
    TriageStore,
    fmt_bytes,
    fmt_delta,
    read_baseline,
)
from jigworks.report.summary import categories as run_categories
from jigworks.report.summary import sizes as run_sizes
from jigworks.report.trace import traces
from jigworks.util.quantity import parse_unit
from jigworks.util.timefmt import iso

TEMPLATES = Path(__file__).parent / "templates"
MAX_RUN_TRACES = 12  # a run page shows the first this many; the test pages have the rest


def slug(*parts: str | None) -> str:
    text = "__".join(p or "-" for p in parts)
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text)


def _num(v: float, unit: str) -> str:
    try:
        u = parse_unit(unit)
        return f"{u.from_base(v):.4g}{u.name}"
    except ValueError:
        return f"{v:.4g}{unit}"


def fmt_value(m: MeasurementRecord) -> str:
    unit = m.display_unit or m.unit
    if m.samples is not None:  # a monitor: its range over the phase
        if not m.summary:
            return f"{m.samples} samples"
        s = m.summary
        return (
            f"{_num(s['min'], unit)}..{_num(s['max'], unit)} "
            f"(mean {_num(s['mean'], unit)}, {m.samples} samples)"
        )
    v = m.value
    if not isinstance(v, int | float) or isinstance(v, bool):
        return "unset" if v is None else str(v)
    return _num(v, unit)


def fmt_bounds(m: MeasurementRecord) -> str:
    parts = []
    for b in m.validators:
        if (
            isinstance(b.value, int | float)
            and not isinstance(b.value, bool)
            and b.op in ("<=", ">=")
        ):
            parts.append(
                f"{b.op} {fmt_value(MeasurementRecord(name='', value=b.value, unit=m.unit, display_unit=m.display_unit))}"
            )
        else:
            parts.append(f"{b.op} {b.value}")
    for b in m.marginal:
        parts.append(
            f"marginal {b.op} {fmt_value(MeasurementRecord(name='', value=b.value, unit=m.unit, display_unit=m.display_unit))}"
        )
    return ", ".join(parts)


def line_chart(
    title: str, metric: str, rows: list[dict[str, Any]], key: str, fmt: Any
) -> dict[str, Any]:
    """A single-series line chart: geometry for the SVG plus hover points."""
    w, h, left, right, top, bottom = 560, 200, 64, 16, 20, 24
    vals = [r[key] for r in rows if r.get(key) is not None]
    rows = [r for r in rows if r.get(key) is not None]
    if not vals:
        return {
            "title": title,
            "metric": metric,
            "w": w,
            "h": h,
            "left": left,
            "right": right,
            "top": top,
            "bottom": bottom,
            "grid": [],
            "points": [],
            "polyline": "",
            "points_json": "[]",
        }
    lo, hi = min(vals), max(vals)
    if lo == hi:
        pad = max(abs(lo) * 0.01, 1.0)
        lo, hi = lo - pad, hi + pad
    else:
        pad = (hi - lo) * 0.15
        lo, hi = lo - pad, hi + pad
    plot_w, plot_h = w - left - right, h - top - bottom

    def x_of(i: int) -> float:
        return left + (plot_w * i / (len(rows) - 1) if len(rows) > 1 else plot_w / 2)

    def y_of(v: float) -> float:
        return top + plot_h * (1 - (v - lo) / (hi - lo))

    points = []
    for i, r in enumerate(rows):
        points.append(
            {
                "x": round(x_of(i), 1),
                "y": round(y_of(r[key]), 1),
                "label": fmt(r[key]),
                "meta": f"{(r.get('commit') or '')[:10]} · {r['run_id']}",
                "run_id": r["run_id"],
                "commit": (r.get("commit") or "")[:10],
            }
        )
    grid = []
    for k in range(4):
        v = lo + (hi - lo) * k / 3
        grid.append({"y": round(y_of(v), 1), "label": fmt(v)})
    return {
        "title": title,
        "metric": metric,
        "w": w,
        "h": h,
        "left": left,
        "right": right,
        "top": top,
        "bottom": bottom,
        "grid": grid,
        "points": points,
        "polyline": " ".join(f"{p['x']},{p['y']}" for p in points),
        "points_json": json.dumps(
            [{"x": p["x"], "label": p["label"], "meta": p["meta"]} for p in points]
        ),
    }


def _fmt_number(value: float, unit: str, display_unit: str | None) -> str:
    return fmt_value(
        MeasurementRecord(name="", value=value, unit=unit, display_unit=display_unit or unit)
    )


def _bytes_fmt_for(rows: list[dict[str, Any]], key: str) -> Any:
    """Exact bytes when the series moves by less than a few KiB, so axis labels stay distinct."""
    vals = [r[key] for r in rows if r.get(key) is not None]
    if vals and max(vals) - min(vals) < 4096:
        return lambda v: f"{v:,.0f} B"
    return _short_bytes


def _short_bytes(v: float) -> str:
    if abs(v) >= 1024 * 1024:
        return f"{v / 1024 / 1024:.2f} MiB"
    if abs(v) >= 1024:
        return f"{v / 1024:.1f} KiB"
    return f"{v:.0f} B"


class ReportBuilder:
    def __init__(self, home: Home, index: Index, config: Config, out: Path):
        self.home = home
        self.index = index
        self.config = config
        self.out = out
        self.tree = ResultsTree(home.results)
        self.env = Environment(
            loader=FileSystemLoader(TEMPLATES), autoescape=select_autoescape(["html", "j2"])
        )
        self.env.globals.update(fmt=fmt_value, bounds=fmt_bounds, slug=slug, generated=iso())
        self.depth = config.report.history
        self.triage = TriageStore(home.triage)
        self.links = self.triage.load()

    def write(self, rel: str, template: str, **ctx: Any) -> None:
        path = self.out / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        root = "../" * rel.count("/")
        html = self.env.get_template(template).render(root=root, **ctx)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(html)
        tmp.replace(path)

    def history(
        self, kind: str, ident: str | None, variant: str | None, target: str | None
    ) -> list[dict[str, Any]]:
        rows = self.index.job_history(ident, variant, target, kind=kind, limit=self.depth)
        return list(reversed(rows))

    def latest_record(self, run_id: str, job_id: str) -> TestRecord | None:
        attempts = sorted(
            (self.tree.job_dir(run_id, job_id) / "attempts").glob("*/record.json"),
            key=lambda p: int(p.parent.name),
        )
        return self.tree.read_record(attempts[-1]) if attempts else None

    def flaky_note(self, history: list[dict[str, Any]]) -> str | None:
        """Both passed and failed on the same artifact within the window (broken never counts)."""
        by_artifact: dict[str, set[str]] = {}
        stations_failed: Counter[str] = Counter()
        stations_passed: set[str] = set()
        for h in history:
            if h["flaky"]:
                by_artifact.setdefault(h["artifact"] or h["run_id"], set()).update(
                    {"passed", "failed"}
                )
            by_artifact.setdefault(h["artifact"] or h["run_id"], set()).add(h["status"])
            if h["status"] == "failed" and h["station_id"]:
                stations_failed[h["station_id"]] += 1
            if h["status"] == "passed" and h["station_id"]:
                stations_passed.add(h["station_id"])
        flaky = [a for a, s in by_artifact.items() if {"passed", "failed"} <= s]
        if not flaky:
            return None
        rate = sum(1 for h in history if h["status"] == "failed") / max(
            1, sum(1 for h in history if h["status"] in ("passed", "failed"))
        )
        note = f"failed {rate:.0%} of the last {len(history)} runs on artifacts that also passed"
        if len(stations_failed) == 1 and stations_passed - set(stations_failed):
            note += f"; failures cluster on {next(iter(stations_failed))}: likely a station problem"
        return note

    # ------------------------------------------------------------------ pages
    def build(self) -> Path:
        self.out.mkdir(parents=True, exist_ok=True)
        runs: list[RunRecord] = []
        for run_id in sorted(self.tree.run_ids(), reverse=True):
            try:
                runs.append(self.tree.read_run(run_id))
            except Exception:
                continue
        self.write("index.html", "index.html.j2", title="Runs", runs=runs)
        test_pages = self.build_tests()
        for run in runs:
            self.build_run(run, test_pages)
        self.build_stations()
        self.build_timeline()
        self.build_trends()
        return self.out / "index.html"

    def build_run(self, run: RunRecord, test_pages: dict[tuple[Any, ...], str]) -> None:
        counts = Counter(j.status for j in run.jobs if j.kind == "test")
        jobs = []
        run_traces = []
        for j in run.jobs:
            ident = j.test_id if j.kind == "test" else j.build_id
            label = f"{j.test_id}:{j.variant}" if j.kind == "test" else f"build {j.build_id}"
            hist = self.history(j.kind, ident, j.variant, j.target)
            if j.kind == "test" and len(run_traces) < MAX_RUN_TRACES:
                rec = self.latest_record(run.run_id, j.job_id)
                if rec is not None:
                    adir = self.tree.attempt_dir(run.run_id, j.job_id, rec.attempt)
                    href = os.path.relpath(adir, self.out / "runs") + "/"
                    for c in traces(rec, adir, href):
                        run_traces.append({**c, "job": label, "status": j.status})
            jobs.append(
                {
                    **j.model_dump(),
                    "label": label + (f" @ {j.target}" if j.target else ""),
                    "page": test_pages.get((j.kind, ident, j.variant, j.target)),
                    "station_page": f"stations/{slug(j.station_id)}.html" if j.station_id else None,
                    "history": hist,
                    "known": self.triage.lookup(self.links, j, None)
                    if j.status in ("failed", "broken")
                    else None,
                }
            )
        sizes = [
            {
                "label": s.label,
                "rom": fmt_bytes(s.rom),
                "ram": fmt_bytes(s.ram),
                "drom": fmt_delta(s.rom, s.base_rom),
                "dram": fmt_delta(s.ram, s.base_ram),
            }
            for s in run_sizes(self.tree, run, read_baseline(self.tree, run))
        ]
        self.write(
            f"runs/{run.run_id}.html",
            "run.html.j2",
            title=f"Run {run.run_id}",
            run=run,
            counts=counts,
            jobs=jobs,
            categories=run_categories(run, self.links),
            sizes=sizes,
            traces=run_traces[:MAX_RUN_TRACES],
        )

    def build_tests(self) -> dict[tuple[Any, ...], str]:
        pages: dict[tuple[Any, ...], str] = {}
        rows = []
        for key in self.index.history_keys():
            kind = key["kind"]
            if kind != "test":
                continue
            ident, variant, target = key["test_id"], key["variant"], key["target"]
            page = f"tests/{slug(ident, variant, target)}.html"
            pages[(kind, ident, variant, target)] = page
            hist = self.history(kind, ident, variant, target)
            if not hist:
                continue
            last = hist[-1]
            latest = self.latest_record(last["run_id"], last["id"])
            charts = []
            if latest is not None:
                for p in latest.phases:
                    for m in p.measurements:
                        if not isinstance(m.value, int | float) or isinstance(m.value, bool):
                            continue
                        series = self.index.measurement_series(
                            latest.test_id, p.name, m.name, target=target, limit=self.depth
                        )
                        series = [s for s in series if s["value"] is not None]
                        if len(series) < 2:
                            continue
                        unit = m.display_unit or m.unit

                        def f(v: float, unit: str = unit, base: str = m.unit) -> str:
                            return fmt_value(
                                MeasurementRecord(name="", value=v, unit=base, display_unit=unit)
                            )

                        charts.append(line_chart(f"{p.name}.{m.name}", m.name, series, "value", f))
            th = history_rows(self.index, hist, _fmt_number)
            # flakiness over native runs: emulation's timing can fail a test natives pass
            emulated = {r["job_id"] for r in th["rows"] if r["emulated"]}
            flaky = self.flaky_note([h for h in hist if h["id"] not in emulated])
            label = f"{ident}:{variant}" + (f" @ {target}" if target else "")
            leaves = [leaf for c in latest.cases for leaf in c.leaves()] if latest else []
            repro_path = self.tree.job_dir(last["run_id"], last["id"]) / "repro.sh"
            repro = os.path.relpath(repro_path, self.out / "tests") if repro_path.exists() else None
            attach_root = (
                os.path.relpath(
                    self.tree.attempt_dir(last["run_id"], last["id"], latest.attempt),
                    self.out / "tests",
                )
                + "/"
                if latest
                else ""
            )
            test_traces = (
                traces(
                    latest,
                    self.tree.attempt_dir(last["run_id"], last["id"], latest.attempt),
                    attach_root,
                )
                if latest
                else []
            )
            native = [r for r in th["rows"] if not r["emulated"]]
            if len(native) >= 2:
                charts.insert(
                    0,
                    line_chart(
                        "Duration (final attempt, native runs)"
                        if emulated
                        else "Duration (final attempt)",
                        "duration",
                        [
                            {"run_id": r["run_id"], "commit": r["commit"], "ms": r["duration_ms"]}
                            for r in reversed(native)
                            if r["status"] == "passed"
                        ],
                        "ms",
                        lambda v: f"{v / 1000:.4g} s",
                    ),
                )
            self.write(
                page,
                "test.html.j2",
                th=th,
                title=label,
                key={"label": label},
                history=hist,
                flaky=flaky,
                labels=latest.labels if latest else {},
                latest=latest,
                charts=charts,
                leaves=leaves,
                repro=str(repro_path) if repro else None,
                attach_root=attach_root,
                traces=test_traces,
            )
            rows.append(
                {
                    "label": label,
                    "page": page,
                    "latest": last["status"],
                    "history": hist,
                    "flaky": bool(flaky),
                    "owner": (latest.labels.get("owner") if latest else None),
                }
            )
        rows.sort(key=lambda r: (r["latest"] == "passed", r["label"]))
        self.write("tests.html", "tests.html.j2", title="Tests", tests=rows)
        return pages

    def build_stations(self) -> None:
        states = self.index.station_states()
        rows = []
        for sid, st in sorted(states.items()):
            events = self.index.station_events(sid, limit=100)
            page = f"stations/{slug(sid)}.html"
            info = {
                "id": sid,
                "state": st["state"],
                "health": st["health"] or 0.0,
                "jobs_seen": st["jobs_seen"] or 0,
                "page": page,
                "last_event": f"{events[0]['kind']} {events[0]['at']}" if events else "",
            }
            rows.append(info)
            self.write(page, "station.html.j2", title=f"Station {sid}", s=info, events=events)
        self.write("stations.html", "stations.html.j2", title="Stations", stations=rows)

    def build_timeline(self) -> None:
        self.write(
            "timeline.html", "timeline.html.j2", title="Timeline", sessions=timeline(self.index)
        )

    def build_trends(self) -> None:
        trends = []
        seen = set()
        for key in self.index.history_keys():
            if key["kind"] != "build" or not key["target"]:
                continue
            k = (key["build_id"], key["target"])
            if k in seen:
                continue
            seen.add(k)
            rows = self.index.artifact_sizes(key["build_id"], key["target"], limit=self.depth)
            if not rows:
                continue
            trends.append(
                {
                    "label": f"{key['build_id']} @ {key['target']}",
                    "charts": [
                        line_chart(
                            "ROM", "ROM", rows, "rom_bytes", _bytes_fmt_for(rows, "rom_bytes")
                        ),
                        line_chart(
                            "RAM", "RAM", rows, "ram_bytes", _bytes_fmt_for(rows, "ram_bytes")
                        ),
                    ],
                }
            )
        trends.sort(key=lambda t: t["label"])
        self.write("trends.html", "trends.html.j2", title="Size trends", trends=trends)


def generate(home: Home, index: Index, config: Config, out: Path | None = None) -> Path:
    return ReportBuilder(home, index, config, out or home.report_dir).build()
