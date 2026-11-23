"""``cpeops calibrate`` — the §10.2 calibration procedure (ARCHITECTURE.md
§10, F10.7 / S-7).

Sweeps per-component confidence thresholds in ``[0.60, 0.99]`` against a
**labelled sample** (a closed gold queue, F10.5/F9.3a) and, for each
component in :data:`cpeops.config.ACTIVE_COMPONENTS`, reports precision and
coverage of "would be RESOLVED" at every threshold — then picks the lowest
one whose precision on the sample reaches ``targets.precision``
(``config/thresholds.yml``).

The "raw pipeline confidence" a title was graded at is **not** re-derived by
re-running L0**: it is read from the record as it already stands (§11.11.2,
the frozen history-push mechanism):

- **blind lane** (``verdict == annotated`` in the queue CSV, F9.3a): the
  record was only ever touched by ``batch --stage l0`` — never by
  ``cpeops.verdict`` — so its current component value/confidence *is* the
  raw L0 proposal. Gold = the blind annotator's CPE (``WFN.unbind``).
- **assisted lane** (``record.assisted`` present, F10.5): *confirm* left the
  component alone, so the current value/confidence is still the raw L0
  proposal, and it agrees with gold by construction (the human accepted it
  as-is). *Edit* rewrote the component to ``human:<identity>`` — the raw L0
  proposal survives one step back, at ``component.history[-1]`` (the last
  entry pushed before the edit that produced the *current* human value).
  Gold = the record's current (human) value.

Both lanes are reported **separately** (S-7 prompt) and combined. Aggregates
only leave this module (I-13): :func:`write_archive` writes a
``PROVENANCE.md`` + ``metrics.json`` with no title, no ``input_id``, no raw
per-row list — the labelled sample and per-row results stay on the machine
that ran the calibration.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from cpegen.wfn import WFN

from .config import ACTIVE_COMPONENTS, Thresholds
from .export import BLIND_FINAL_VERDICTS, read_queue_csv
from .records import RecordError, RecordStore, atomic_write_text, input_id_for

THRESHOLD_LO = 0.60
THRESHOLD_HI = 0.99
THRESHOLD_STEP = 0.01
LANES = ("blind", "assisted")


class CalibrateError(ValueError):
    """The calibration cannot run as asked (no labels, no matching records)."""


@dataclass
class Sample:
    component: str
    lane: str
    confidence: float
    correct: bool


def _wfn_value(wfn: WFN, name: str) -> str | None:
    from cpegen.wfn import Logical
    value = getattr(wfn, name)
    if value is Logical.ANY:
        return "*"
    if value is Logical.NA:
        return "-"
    return str(value)


def _blind_samples(row: dict[str, Any], record: dict[str, Any] | None) -> list[Sample]:
    """One :class:`Sample` per active component the blind CPE and the
    record agree can be compared — the record's own (never human-touched)
    value/confidence is the raw pipeline proposal (module doc)."""
    if record is None:
        return []
    cpe = (row.get("cpe") or "").strip()
    if not cpe:
        return []
    try:
        gold = WFN.unbind(cpe)
    except Exception:
        return []
    out = []
    for name in ACTIVE_COMPONENTS:
        comp = record.get(name) or {}
        conf = comp.get("confidence")
        if conf is None:
            continue
        gv = _wfn_value(gold, name)
        pv = comp.get("value")
        if name == "version" and pv is None:
            pv = "*"
        out.append(Sample(name, "blind", float(conf), gv == pv))
    return out


def _assisted_samples(record: dict[str, Any]) -> list[Sample]:
    """One :class:`Sample` per active component with a raw pipeline value
    recoverable from the record: unedited (confirm) → current value/conf,
    correct by construction; edited (``human:*``) → the entry just before
    the edit in ``component.history`` (the raw L0 proposal), graded against
    the record's current (human) value. A component with no such entry
    (nothing to grade — L0 never proposed anything there) is skipped."""
    out = []
    for name in ACTIVE_COMPONENTS:
        comp = record.get(name) or {}
        gold_value = comp.get("value")
        source = str(comp.get("source") or "")
        if source.startswith("human:"):
            history = comp.get("history") or []
            if not history:
                continue
            prior = history[-1]
            if prior.get("value") is None and prior.get("source") is None:
                continue
            conf = prior.get("confidence")
            if conf is None:
                continue
            raw_value = prior.get("value")
            if name == "version" and raw_value is None:
                raw_value = "*"
            out.append(Sample(name, "assisted", float(conf), raw_value == gold_value))
        else:
            conf = comp.get("confidence")
            if conf is None:
                continue
            out.append(Sample(name, "assisted", float(conf), True))
    return out


def collect_samples(queue_rows: list[dict[str, Any]], store: RecordStore) -> list[Sample]:
    """Every gradable :class:`Sample` in the queue, both lanes. Rows with no
    matching record, or a ``not_software`` verdict, contribute nothing (no
    triple to grade)."""
    samples: list[Sample] = []
    for row in queue_rows:
        title = (row.get("title") or "").strip()
        if not title:
            continue
        verdict = (row.get("verdict") or "").strip()
        try:
            record = store.load(input_id_for(title))
        except RecordError:
            record = None
        if verdict in BLIND_FINAL_VERDICTS:
            if verdict == "annotated":
                samples.extend(_blind_samples(row, record))
            continue
        if record is not None and record.get("assisted") and record.get("state") != "NOT_APPLICABLE":
            samples.extend(_assisted_samples(record))
    return samples


def _thresholds_range() -> list[float]:
    n = round((THRESHOLD_HI - THRESHOLD_LO) / THRESHOLD_STEP)
    return [round(THRESHOLD_LO + i * THRESHOLD_STEP, 2) for i in range(n + 1)]


def sweep(samples: list[Sample]) -> list[dict[str, Any]]:
    """Precision/coverage of "confidence >= t" (a proxy for "would be
    RESOLVED") at every threshold in ``[0.60, 0.99]``, over ``samples``
    (already filtered to one component/lane, or combined)."""
    total = len(samples)
    out = []
    for t in _thresholds_range():
        subset = [s for s in samples if s.confidence >= t]
        n = len(subset)
        precision = round(sum(1 for s in subset if s.correct) / n, 4) if n else None
        coverage = round(n / total, 4) if total else 0.0
        out.append({"threshold": t, "n": n, "precision": precision, "coverage": coverage})
    return out


def pick(sweep_rows: list[dict[str, Any]], target: float, current: float) -> dict[str, Any]:
    """Lowest threshold whose precision reaches ``target``; else ``current``
    unchanged (§10.2 step 4 — never lower the target, never guess)."""
    for row in sweep_rows:
        if row["precision"] is not None and row["precision"] >= target:
            return {"picked": row["threshold"], "precision": row["precision"],
                    "coverage": row["coverage"], "met_target": True}
    at_current = next((r for r in sweep_rows if r["threshold"] == round(current, 2)), None)
    return {"picked": current, "precision": at_current["precision"] if at_current else None,
            "coverage": at_current["coverage"] if at_current else None, "met_target": False}


@dataclass
class ComponentCalibration:
    component: str
    current: float
    target: float
    by_lane: dict[str, dict[str, Any]] = field(default_factory=dict)   # lane -> pick()
    combined: dict[str, Any] = field(default_factory=dict)             # pick() over both lanes
    n_blind: int = 0
    n_assisted: int = 0


@dataclass
class CalibrationReport:
    origin: str
    n_rows: int
    components: dict[str, ComponentCalibration]
    lane_counts: dict[str, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "origin": self.origin,
            "n_rows": self.n_rows,
            "lane_counts": self.lane_counts,
            "components": {
                name: {
                    "current": c.current, "target": c.target,
                    "n_blind": c.n_blind, "n_assisted": c.n_assisted,
                    "by_lane": c.by_lane, "combined": c.combined,
                }
                for name, c in self.components.items()
            },
        }


def calibrate(queue_rows: list[dict[str, Any]], store: RecordStore, thresholds: Thresholds,
              *, origin: str = "") -> CalibrationReport:
    """The full §10.2 step-3/4 sweep+pick, per component and per lane (S-7:
    "report both lanes separately"), plus the combined pick that would
    actually be applied. Pure over the queue rows and the record store —
    no clock, no writes."""
    samples = collect_samples(queue_rows, store)
    lane_counts = {"blind": sum(1 for s in samples if s.lane == "blind"),
                  "assisted": sum(1 for s in samples if s.lane == "assisted")}
    target = float(thresholds.raw.get("targets", {}).get("precision", 0.95))
    components: dict[str, ComponentCalibration] = {}
    for name in ACTIVE_COMPONENTS:
        current = thresholds.resolve(name)
        comp_samples = [s for s in samples if s.component == name]
        cc = ComponentCalibration(
            component=name, current=current, target=target,
            n_blind=sum(1 for s in comp_samples if s.lane == "blind"),
            n_assisted=sum(1 for s in comp_samples if s.lane == "assisted"))
        for lane in LANES:
            lane_samples = [s for s in comp_samples if s.lane == lane]
            if not lane_samples:
                cc.by_lane[lane] = {"picked": current, "precision": None, "coverage": 0.0, "met_target": False}
                continue
            cc.by_lane[lane] = pick(sweep(lane_samples), target, current)
        cc.combined = pick(sweep(comp_samples), target, current) if comp_samples else \
            {"picked": current, "precision": None, "coverage": 0.0, "met_target": False}
        components[name] = cc
    return CalibrationReport(origin=origin, n_rows=len(queue_rows), components=components,
                             lane_counts=lane_counts)


def write_archive(directory: "str", report: CalibrationReport, *, queue_path: str,
                  machine: str, code_note: str) -> None:
    """``PROVENANCE.md`` + ``metrics.json`` — aggregates only (I-13): no
    title, no ``input_id``, no per-row list, only counts and the
    threshold/precision/coverage tables."""
    from pathlib import Path
    d = Path(directory)
    d.mkdir(parents=True, exist_ok=True)
    atomic_write_text(d / "metrics.json", json.dumps(report.to_dict(), ensure_ascii=False, indent=1) + "\n")
    lines = [f"# PROVENANCE — {d.name}", "",
            f"- **Queue (labelled sample)**: `{queue_path}` — path only, the file itself stays "
            "outside git (I-13); nothing here reproduces a title or an `input_id`.",
            f"- **Machine**: {machine}",
            f"- **Rows in queue**: {report.n_rows}; gradable samples — blind {report.lane_counts['blind']}, "
            f"assisted {report.lane_counts['assisted']}",
            f"- **Origin**: {report.origin or '(all)'}",
            f"- **Code**: {code_note}",
            "", "## Per-component pick (combined, both lanes)", "",
            "| component | current | target | picked | precision | coverage | met target |",
            "|---|---|---|---|---|---|---|"]
    for name, c in report.components.items():
        p = c.combined
        lines.append(f"| {name} | {c.current:.2f} | {c.target:.2f} | {p['picked']:.2f} | "
                     f"{p['precision'] if p['precision'] is not None else '—'} | "
                     f"{p['coverage'] if p['coverage'] is not None else '—'} | {p['met_target']} |")
    lines.append("")
    lines.append("## Per-lane pick")
    lines.append("")
    lines.append("| component | lane | n | picked | precision | coverage | met target |")
    lines.append("|---|---|---|---|---|---|---|")
    for name, c in report.components.items():
        for lane in LANES:
            n = c.n_blind if lane == "blind" else c.n_assisted
            p = c.by_lane[lane]
            lines.append(f"| {name} | {lane} | {n} | {p['picked']:.2f} | "
                         f"{p['precision'] if p['precision'] is not None else '—'} | "
                         f"{p['coverage'] if p['coverage'] is not None else '—'} | {p['met_target']} |")
    atomic_write_text(d / "PROVENANCE.md", "\n".join(lines) + "\n")


__all__ = ["CalibrateError", "CalibrationReport", "ComponentCalibration", "LANES", "Sample",
           "THRESHOLD_HI", "THRESHOLD_LO", "THRESHOLD_STEP", "calibrate", "collect_samples",
           "pick", "read_queue_csv", "sweep", "write_archive"]
