"""cpeops.benchmark -- per-origin measurement (F9.4, S-9.4, ARCHITECTURE.md
INVARIANTS I-10/I-13).

Pure functions over records + an :class:`~cpeops.resolve.Index`: state and
M-rule distribution after L0, the "resolved for free" rate (``RESOLVED`` --
a dictionary match, zero model tokens), and the A/B/C generation-case
distribution (:func:`cpeops.generate.case_for`, same code the ``generate``
CLI uses -- never a second classifier). Blind/assisted agreement,
accept-as-is rate and the ``not_software`` counts are **not** recomputed
here: :func:`origin_report` calls :func:`cpeops.export.bias_report`
directly, so a benchmark run and ``export --gold --bias`` can never
disagree about those numbers.

Everything here returns aggregates only (I-13): no title, no ``input_id``.
"""

from __future__ import annotations

from collections import Counter
from typing import Any, Iterable

from .export import bias_report
from .generate import case_for
from .records import RecordStore
from .resolve import Index


def _rule_label(record: dict[str, Any]) -> str:
    rule = (record.get("match") or {}).get("rule")
    if not rule:
        return "none"
    return "M1B" if rule == "M1B-range" else str(rule)


def state_distribution(records: Iterable[dict[str, Any]]) -> dict[str, int]:
    return dict(Counter(str(r.get("state") or "none") for r in records))


def rule_distribution(records: Iterable[dict[str, Any]]) -> dict[str, int]:
    return dict(Counter(_rule_label(r) for r in records))


def resolved_for_free_rate(records: list[dict[str, Any]]) -> float:
    """Share of records that reached ``RESOLVED`` at L0 -- a dictionary
    match, no model call, ever (ARCHITECTURE.md §12: "resolved for free").

    A record that only reached ``RESOLVED`` after an L2 call (resolve-again,
    §4.5) is excluded: the call cost tokens even though the match itself was
    free (S-12, demo-agencia rehearsal: 4/175 at L0 vs. 11/175 counting
    resolve-again -- the two are not the same claim)."""
    if not records:
        return 0.0
    resolved = sum(1 for r in records
                    if r.get("state") == "RESOLVED"
                    and not (r.get("enrichment") or {}).get("l2"))
    return round(resolved / len(records), 4)


def case_distribution(records: Iterable[dict[str, Any]], index: Index) -> dict[str, int]:
    """One :func:`cpeops.generate.case_for` call per record -- the same
    classifier ``cpeops generate`` runs, not a second implementation."""
    counts: Counter[str] = Counter()
    for record in records:
        decision = case_for(record, index)
        counts[decision.case or "none"] += 1
    return dict(counts)


def origin_report(records: list[dict[str, Any]], index: Index,
                  queue_rows: list[dict[str, Any]], store: RecordStore,
                  *, origin: str = "") -> dict[str, Any]:
    """Aggregates for one origin: new code (state/rule/case distribution,
    resolved-for-free) plus the reused :func:`cpeops.export.bias_report`
    (blind/assisted agreement, accept-as-is rate, ``not_software``
    counts) -- same function ``export --gold --bias`` calls."""
    return {
        "origin": origin,
        "n_records": len(records),
        "state_distribution": state_distribution(records),
        "rule_distribution": rule_distribution(records),
        "resolved_for_free_rate": resolved_for_free_rate(records),
        "case_distribution": case_distribution(records, index),
        "bias": bias_report(queue_rows, store),
    }
