"""Traces in the report: a sampled series attachment (a meter's ``meter-1.csv``, a monitor's CSV)
drawn as an SVG, with the phase's limits as reference lines.

A series CSV starts ``t_s,<column>``; the column ends in its SI unit (``current_A``). The chart
shows each pixel column's min..max as a band and its mean as a line, so a 2 s, 1 kHz trace keeps
its spikes, and labels values in the unit the phase's measurement was declared in.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from jigworks.records.models import MeasurementRecord, TestRecord
from jigworks.util.quantity import parse_unit

MAX_BYTES = 64 * 1024 * 1024  # bigger traces stay links: the report is built in one pass
W, H, LEFT, RIGHT, TOP, BOTTOM = 560, 200, 64, 16, 20, 24


def _fmt(v: float, unit: str, digits: int = 4) -> str:
    try:
        u = parse_unit(unit)
        return f"{u.from_base(v):.{digits}g}{u.name}"
    except ValueError:
        return f"{v:.{digits}g}{unit}"


def read_series(path: Path) -> tuple[str, list[float], list[float]] | None:
    """(column, times, values) for a series CSV; None for any other file."""
    if path.suffix != ".csv" or not path.is_file() or path.stat().st_size > MAX_BYTES:
        return None
    ts: list[float] = []
    vs: list[float] = []
    with path.open() as f:
        head = f.readline().strip().split(",")
        if len(head) != 2 or head[0] != "t_s":
            return None
        for line in f:
            a, _, b = line.partition(",")
            try:
                ts.append(float(a))
                vs.append(float(b))
            except ValueError:
                continue
    return (head[1], ts, vs) if vs else None


def _measurement_for(column: str, ms: list[MeasurementRecord]) -> MeasurementRecord | None:
    """The phase's measurement this series backs: by name (a monitor's), else by unit."""
    numeric = [m for m in ms if m.unit]
    for m in numeric:
        if column == m.name or column.startswith(f"{m.name}_"):
            return m
    base = column.rsplit("_", 1)[-1] if "_" in column else ""
    return next((m for m in numeric if m.unit == base), None)


def trace_chart(
    title: str, column: str, ts: list[float], vs: list[float], m: MeasurementRecord | None
) -> dict[str, Any]:
    base = m.unit if m else (column.rsplit("_", 1)[-1] if "_" in column else "")
    unit = (m.display_unit or m.unit) if m else base
    refs = []
    if m:
        for b, kind in [(b, "limit") for b in m.validators] + [(b, "marginal") for b in m.marginal]:
            if b.op in ("<=", ">=") and isinstance(b.value, int | float):
                refs.append({"value": float(b.value), "kind": kind, "op": b.op})
    lo = min([*vs, *(r["value"] for r in refs)])
    hi = max([*vs, *(r["value"] for r in refs)])
    pad = (hi - lo) * 0.08 or max(abs(hi) * 0.05, 1e-12)
    lo, hi = lo - pad, hi + pad
    plot_w, plot_h = W - LEFT - RIGHT, H - TOP - BOTTOM
    t0, t1 = ts[0], ts[-1]
    span = (t1 - t0) or 1.0

    def y_of(v: float) -> float:
        return round(TOP + plot_h * (1 - (v - lo) / (hi - lo)), 1)

    cols: list[list[float]] = [[] for _ in range(plot_w)]
    for t, v in zip(ts, vs, strict=True):
        cols[min(plot_w - 1, int((t - t0) / span * plot_w))].append(v)
    top, bot, mean = [], [], []
    for i, c in enumerate(cols):
        if not c:
            continue
        x = LEFT + i + 0.5
        top.append(f"{x},{y_of(max(c))}")
        bot.append(f"{x},{y_of(min(c))}")
        mean.append(f"{x},{y_of(sum(c) / len(c))}")
    s = sorted(vs)
    n = len(s)
    p99 = s[min(n - 1, max(0, int(0.99 * n + 0.5) - 1))]
    return {
        "title": title,
        "w": W,
        "h": H,
        "left": LEFT,
        "right": RIGHT,
        "top": TOP,
        "bottom": BOTTOM,
        "band": " ".join(top + bot[::-1]),
        "mean": " ".join(mean),
        "grid": [
            {"y": y_of(lo + (hi - lo) * k / 3), "label": _fmt(lo + (hi - lo) * k / 3, unit, 3)}
            for k in range(4)
        ],
        "refs": [
            {
                **r,
                "y": y_of(r["value"]),
                "label": f"{'marginal ' if r['kind'] == 'marginal' else ''}{r['op']} "
                f"{_fmt(r['value'], unit)}",
            }
            for r in refs
        ],
        "duration": f"{span:.3g} s",
        "summary": (
            f"{n} samples at {(n - 1) / span:.4g} Hz · mean {_fmt(sum(vs) / n, unit)} · p99 {_fmt(p99, unit)} · "
            f"min {_fmt(s[0], unit)} · max {_fmt(s[-1], unit)}"
        ),
    }


def traces(record: TestRecord, attempt_dir: Path, href_root: str) -> list[dict[str, Any]]:
    """Charts for the record's series attachments, phase by phase."""
    out = []
    for p in record.phases:
        for a in p.attachments:
            parsed = read_series(attempt_dir / a)
            if parsed is None:
                continue
            column, ts, vs = parsed
            name = a.split("/")[-1]
            chart = trace_chart(
                f"{p.name} · {name}", column, ts, vs, _measurement_for(column, p.measurements)
            )
            chart["href"] = href_root + a
            out.append(chart)
    return out
