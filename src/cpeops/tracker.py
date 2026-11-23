"""Transitions, history and the rendered tracker (ARCHITECTURE.md §6.7, §7).

- ``data/records/<input_id>.json`` is the truth (:mod:`cpeops.records`).
- ``data/history.jsonl`` is append-only: one line per transition,
  ``{input_id, from, to, actor, identity, reason, at}``.
- ``data/tracker.md`` is a *view*, regenerated from the records and never
  hand-edited — a hand-edited tracker is how fabricated rows survived in
  career-ops (2026-07-30).

:func:`Tracker.transition` is the only way a record changes state: it
runs :meth:`cpeops.states.StateMachine.guard`, saves the record (schema
gate, atomic) and then appends the history line.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from .config import ACTIVE_COMPONENTS, Thresholds
from .records import RecordStore, atomic_write_text, utc_now
from .states import StateMachine

HISTORY_FIELDS = ("input_id", "from", "to", "actor", "identity", "reason", "at")


class TransitionRefused(ValueError):
    """A guard or the transition table refused the change; nothing was written."""


class TrackerError(ValueError):
    """History or render failure (e.g. nothing to render)."""


def read_history(path: Path | str) -> list[dict[str, Any]]:
    path = Path(path)
    if not path.is_file():
        return []
    lines: list[dict[str, Any]] = []
    with open(path, encoding="utf-8") as fh:
        for n, raw in enumerate(fh, 1):
            raw = raw.strip()
            if not raw:
                continue
            try:
                entry = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise TrackerError(f"{path}:{n}: not JSON ({exc})") from exc
            if not isinstance(entry, dict):
                raise TrackerError(f"{path}:{n}: not an object")
            lines.append(entry)
    return lines


def append_history(path: Path | str, entry: dict[str, Any]) -> None:
    path = Path(path)
    missing = [f for f in HISTORY_FIELDS if f not in entry]
    if missing:
        raise TrackerError(f"history entry missing {missing}")
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps({f: entry[f] for f in HISTORY_FIELDS}, ensure_ascii=False) + "\n")


@dataclass
class Tracker:
    store: RecordStore
    machine: StateMachine
    history_path: Path
    thresholds: Thresholds | None = None

    def transition(self, record: dict[str, Any], to: str, *, actor: str,
                   identity: str | None = None, reason: str | None = None,
                   ctx: dict[str, Any] | None = None,
                   now: datetime | None = None) -> dict[str, Any]:
        """Move ``record`` to state ``to`` or raise :class:`TransitionRefused`."""
        frm = record.get("state")
        at = utc_now(now)
        context = {"identity": identity, "reason": reason, "at": at,
                   "thresholds": self.thresholds}
        context.update(ctx or {})
        result = self.machine.guard(frm, to, actor, record, context)
        if not result.ok:
            raise TransitionRefused(
                f"{record.get('input_id')}: {frm} -> {to} by {actor} refused: "
                + "; ".join(result.failures))
        record["state"] = to
        record["state_reason"] = reason
        self.store.save(record, now=now)
        append_history(self.history_path, {
            "input_id": record["input_id"], "from": frm, "to": to, "actor": actor,
            "identity": identity, "reason": reason, "at": at})
        return record


# ---------------------------------------------------------------- render

def _min_confidence(record: dict[str, Any]) -> float | None:
    values = []
    for name in ACTIVE_COMPONENTS:
        comp = record.get(name) or {}
        if comp.get("value") is None:
            continue
        values.append(float(comp.get("confidence") or 0.0))
    return min(values) if values else None


def _cell(value: Any) -> str:
    if value is None or value == "":
        return "—"
    return str(value).replace("|", "\\|").replace("\n", " ")


def render_tracker(records: Iterable[dict[str, Any]], machine: StateMachine,
                   *, now: datetime | None = None,
                   calibrated: bool | None = None) -> str:
    """Markdown view: header counts per state and per origin, one table per
    state in ``states.yml`` order. Raises :class:`TrackerError` on zero
    records — an empty tracker is an error, not an empty page."""
    rows = list(records)
    if not rows:
        raise TrackerError("no records to render")
    by_state: dict[str, list[dict[str, Any]]] = {s: [] for s in machine.states}
    unknown: list[dict[str, Any]] = []
    for r in rows:
        by_state.get(r.get("state"), unknown).append(r)
    origins = Counter(r.get("origin", "") for r in rows)

    out = ["# cpe-ops tracker", "",
           f"> Rendered {utc_now(now)} from {len(rows)} records. "
           "This file is a view: edit records, never this table."
           + ("" if calibrated is None else
              f" Thresholds calibrated: {'yes' if calibrated else 'no'}."),
           "", "## Counts", "", "| State | Records |", "|---|---|"]
    for state in machine.states:
        out.append(f"| {state} | {len(by_state[state])} |")
    if unknown:
        out.append(f"| (unknown) | {len(unknown)} |")
    out += ["", "| Origin | Records |", "|---|---|"]
    for origin, n in sorted(origins.items()):
        out.append(f"| {_cell(origin)} | {n} |")
    for state in machine.states:
        group = by_state[state]
        if not group:
            continue
        out += ["", f"## {state} ({len(group)})", "",
                "| input_id | input | origin | cpe | rule | reason | confidence (min) | updated_at |",
                "|---|---|---|---|---|---|---|---|"]
        for r in sorted(group, key=lambda x: (x.get("origin", ""), x.get("input", ""))):
            cpe = r.get("cpe") or (r.get("proposal") or {}).get("cpe")
            rule = (r.get("match") or {}).get("rule")
            conf = _min_confidence(r)
            out.append("| %s | %s | %s | %s | %s | %s | %s | %s |" % (
                _cell(r.get("input_id")), _cell(r.get("input")), _cell(r.get("origin")),
                _cell(cpe), _cell(rule), _cell(r.get("state_reason")),
                "—" if conf is None else f"{conf:.2f}", _cell(r.get("updated_at"))))
    if unknown:
        out += ["", "## (unknown state)", ""]
        out += [f"- {_cell(r.get('input_id'))}: state {_cell(r.get('state'))}" for r in unknown]
    return "\n".join(out) + "\n"


def write_tracker(path: Path | str, records: Iterable[dict[str, Any]], machine: StateMachine,
                  **kwargs: Any) -> str:
    text = render_tracker(records, machine, **kwargs)
    atomic_write_text(Path(path), text)
    return text
