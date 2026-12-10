"""History across runs for one test, and a timeline of which station ran what, when.

Both read only the index (attempts, jobs, runs, measurements, diagnoses), so they cost nothing
at run time and work on any results tree the index was rebuilt from.
"""

from __future__ import annotations

import statistics
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from jigworks.records.index import Index

SESSION_GAP = timedelta(minutes=30)  # a quieter gap than this starts a new timeline session
MAX_SESSIONS = 6
MAX_MEASUREMENT_COLUMNS = 4


def _when(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def fmt_ms(ms: float | None) -> str:
    if ms is None:
        return ""
    s = ms / 1000
    if s < 60:
        return f"{s:.1f} s"
    m, s = divmod(round(s), 60)
    if m < 60:
        return f"{m}m {s:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h {m:02d}m"


def _local(dt: datetime) -> str:
    return dt.astimezone().strftime("%b %d %H:%M:%S")


# ------------------------------------------------------------------ test history
def history_rows(index: Index, hist: list[dict[str, Any]], fmt_measurement: Any) -> dict[str, Any]:
    """Rows (newest first) and a summary for one test's job history (``Index.job_history``).

    ``fmt_measurement(value, unit, display_unit)`` formats a numeric measurement.
    """
    job_ids = [h["id"] for h in hist]
    attempts: dict[str, list[dict[str, Any]]] = {}
    for a in index.attempts_of(job_ids):
        attempts.setdefault(a["job_id"], []).append(a)

    # The final attempt's numeric measurements, as columns (most common names first).
    finals = {j: a[-1]["n"] for j, a in attempts.items() if a}
    values: dict[str, dict[str, str]] = {}
    names: Counter[str] = Counter()
    for m in index.measurements_of(job_ids):
        if m["value"] is None or finals.get(m["job_id"]) != m["attempt"]:
            continue
        col = f"{m['phase']}.{m['name']}"
        names[col] += 1
        values.setdefault(m["job_id"], {})[col] = fmt_measurement(
            m["value"], m["unit"] or "", m["display_unit"]
        )
    columns = [c for c, _ in names.most_common(MAX_MEASUREMENT_COLUMNS)]

    rows = []
    for h in reversed(hist):  # newest first
        tries = attempts.get(h["id"], [])
        last = tries[-1] if tries else None
        stations = []
        for a in tries:
            if a["station_id"] and a["station_id"] not in stations:
                stations.append(a["station_id"])
        started = _when(h["started_at"])
        rows.append(
            {
                "job_id": h["id"],
                "run_id": h["run_id"],
                "started": _local(started) if started else "",
                "commit": (h.get("commit") or "")[:10],
                "event": h.get("event") or "",
                "ref": h.get("ref") or "",
                "status": h["status"],
                "attempts": h["attempts"] or len(tries),
                "tries": [
                    {
                        "n": a["n"],
                        "status": a["status"],
                        "station": a["station_id"],
                        "duration_ms": a["duration_ms"],
                    }
                    for a in tries
                ],
                "stations": stations,
                "duration_ms": last["duration_ms"] if last else None,
                "duration": fmt_ms(last["duration_ms"]) if last else "",
                "codes": sorted({c for a in tries for c in a["codes"]}),
                "vals": [values.get(h["id"], {}).get(c, "") for c in columns],
                "flaky": bool(h.get("flaky")),
                # ran under emulation (decision 0009): kept out of the native figures below
                "emulated": any(a.get("emulated") for a in tries),
            }
        )
    native = [r for r in rows if not r["emulated"]]
    emulated = [r for r in rows if r["emulated"]]
    summary = _summary(native)
    if emulated:
        e = _summary(emulated)
        summary["emulated"] = {
            k: e[k] for k in ("runs", "passed", "failed", "pass_rate", "retried", "median")
        }
    return {"rows": rows, "columns": columns, "summary": summary}


def _summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Pass rate, retries and durations over these rows (one kind: native, or emulated)."""
    status = Counter(r["status"] for r in rows)
    decided = status["passed"] + status["failed"]
    first_try = sum(1 for r in rows if r["status"] == "passed" and r["attempts"] <= 1)
    durations = [r["duration_ms"] for r in rows if r["status"] == "passed" and r["duration_ms"]]
    by_station: dict[str, Counter[str]] = {}
    passes_on: dict[str, list[int]] = {}
    for r in rows:
        for t in r["tries"]:
            if t["station"]:
                by_station.setdefault(t["station"], Counter())[t["status"]] += 1
                if t["status"] == "passed" and t["duration_ms"]:
                    passes_on.setdefault(t["station"], []).append(t["duration_ms"])
    summary = {
        "runs": len(rows),
        "passed": status["passed"],
        "failed": status["failed"],
        "broken": status["broken"],
        "other": len(rows) - decided - status["broken"],
        "pass_rate": f"{status['passed'] / decided:.0%}" if decided else "",
        "first_try": first_try,
        "retried": sum(1 for r in rows if r["attempts"] > 1),
        "median": fmt_ms(statistics.median(durations)) if durations else "",
        "slowest": fmt_ms(max(durations)) if durations else "",
        "fastest": fmt_ms(min(durations)) if durations else "",
        "stations": [
            {
                "id": sid,
                "attempts": sum(c.values()),
                "passed": c["passed"],
                "failed": c["failed"],
                "broken": c["broken"],
                "median": fmt_ms(statistics.median(passes_on[sid])) if passes_on.get(sid) else "",
            }
            for sid, c in sorted(by_station.items())
        ],
    }
    return summary


# ------------------------------------------------------------------ timeline
@dataclass
class _Bar:
    lane: str
    start: datetime
    end: datetime
    attempt: dict[str, Any]


@dataclass
class _Session:
    bars: list[_Bar] = field(default_factory=list)

    @property
    def start(self) -> datetime:
        return min(b.start for b in self.bars)

    @property
    def end(self) -> datetime:
        return max(b.end for b in self.bars)


def _lane(a: dict[str, Any]) -> str:
    if a["station_id"]:
        return a["station_id"]
    if a.get("kind") == "build" or "/build:" in (a["test_id"] or ""):
        return "builds"
    return "emulated" if a.get("variant_kind") == "emulated" else "host"


def _label(a: dict[str, Any]) -> str:
    tid = a["test_id"] or ""
    name = tid.split("/", 1)[-1]
    if name.startswith("build:"):
        return f"build {name[6:]}" + (f" @ {a['target']}" if a["target"] else "")
    return f"{name}:{a['variant']}" + (f" @ {a['target']}" if a["target"] else "")


def _sessions(attempts: list[dict[str, Any]]) -> list[_Session]:
    bars = []
    for a in attempts:
        start = _when(a["started_at"])
        if start is None:
            continue
        end = start + timedelta(milliseconds=max(a["duration_ms"] or 0, 0))
        bars.append(_Bar(_lane(a), start, end, a))
    bars.sort(key=lambda b: b.start)
    sessions: list[_Session] = []
    for b in bars:
        if sessions and b.start - sessions[-1].end <= SESSION_GAP:
            sessions[-1].bars.append(b)
        else:
            sessions.append(_Session([b]))
    return sessions


def _pack(bars: list[_Bar]) -> list[list[_Bar]]:
    """Overlapping bars in one lane (parallel builds) go on separate rows."""
    rows: list[list[_Bar]] = []
    for b in sorted(bars, key=lambda b: b.start):
        for r in rows:
            if r[-1].end <= b.start:
                r.append(b)
                break
        else:
            rows.append([b])
    return rows


def _ticks(start: datetime, span_s: float) -> list[tuple[float, str]]:
    steps = [10, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 10800, 21600]
    step = next((s for s in steps if span_s / s <= 8), 43200)
    local = start.astimezone()
    # Round times: a multiple of the step in local time (hours and minutes on the clock).
    offset = local.utcoffset() or timedelta(0)
    wall = local.timestamp() + offset.total_seconds()
    t = datetime.fromtimestamp((int(wall) // step + 1) * step - offset.total_seconds()).astimezone()
    out = []
    while (t - local).total_seconds() <= span_s:
        fmt = "%H:%M:%S" if step < 60 else "%H:%M"
        out.append(((t - local).total_seconds(), t.strftime(fmt)))
        t += timedelta(seconds=step)
    return out


def timeline(index: Index, limit: int = 2000) -> list[dict[str, Any]]:
    """Recent activity in sessions (newest first), each with SVG geometry for a lane chart."""
    attempts = index.recent_attempts(limit)
    sessions = _sessions(attempts)
    if len(attempts) >= limit and len(sessions) > 1:
        sessions = sessions[1:]  # the oldest one may be cut off by the limit
    sessions = sessions[-MAX_SESSIONS:]
    out = []
    w, left, right, top, row_h, gap = 1100, 240, 16, 26, 18, 6
    for s in reversed(sessions):
        span_s = max((s.end - s.start).total_seconds(), 1.0)
        plot_w = w - left - right

        def x_of(
            t: datetime, s: _Session = s, span_s: float = span_s, plot_w: int = plot_w
        ) -> float:
            return left + plot_w * (t - s.start).total_seconds() / span_s

        by_lane: dict[str, list[_Bar]] = {}
        for b in s.bars:
            by_lane.setdefault(b.lane, []).append(b)
        order = sorted(by_lane, key=lambda k: (k in ("builds", "host", "emulated"), k))
        lanes, bars = [], []
        y = top
        for name in order:
            rows = _pack(by_lane[name])
            busy = _busy_s(by_lane[name])
            lanes.append(
                {
                    "name": name,
                    "y": y,
                    "h": len(rows) * row_h,
                    "busy": f"{busy / span_s:.0%}",
                    "attempts": len(by_lane[name]),
                    "station": name not in ("builds", "host", "emulated"),
                }
            )
            for i, r in enumerate(rows):
                for b in r:
                    a = b.attempt
                    x0, x1 = x_of(b.start), x_of(b.end)
                    bars.append(
                        {
                            "x": round(x0, 1),
                            "y": y + i * row_h + 2,
                            "w": round(max(x1 - x0, 1.5), 1),
                            "h": row_h - 4,
                            "status": a["status"] or "unknown",
                            "run_id": a["run_id"],
                            "title": (
                                f"{_label(a)} · attempt {a['n']} · {a['status']} · "
                                f"{fmt_ms(a['duration_ms'])} · {_local(b.start)} · {a['run_id']}"
                            ),
                        }
                    )
            y += len(rows) * row_h + gap
        statuses = Counter(b.attempt["status"] for b in s.bars)
        out.append(
            {
                "w": w,
                "h": y + 18,
                "left": left,
                "right": right,
                "top": top,
                "lanes": lanes,
                "bars": bars,
                "ticks": [
                    {"x": round(left + plot_w * t / span_s, 1), "label": lbl}
                    for t, lbl in _ticks(s.start, span_s)
                ],
                "start": _local(s.start),
                "end": _local(s.end),
                "span": fmt_ms(span_s * 1000),
                "runs": len({b.attempt["run_id"] for b in s.bars}),
                "attempts": len(s.bars),
                "statuses": dict(statuses.most_common()),
            }
        )
    return out


def _busy_s(bars: list[_Bar]) -> float:
    """Seconds covered by at least one bar (overlaps counted once)."""
    total, cur_s, cur_e = 0.0, None, None
    for b in sorted(bars, key=lambda b: b.start):
        if cur_e is None or b.start > cur_e:
            if cur_e is not None and cur_s is not None:
                total += (cur_e - cur_s).total_seconds()
            cur_s, cur_e = b.start, b.end
        else:
            cur_e = max(cur_e, b.end)
    if cur_e is not None and cur_s is not None:
        total += (cur_e - cur_s).total_seconds()
    return total
