"""``cpeops export --results`` — the old ``results.csv`` view generated from records (ARCHITECTURE.md §2.2, §12 row 3).

The old pipeline (``cpegen run`` / ``reclassify``) writes one
``pipeline.RowResult`` per title; ``cpegen reclassify`` and ``vulns.py``
read that CSV. cpe-ops keeps records instead, so this module renders the
same columns **from records** — a view, never a second source of truth:

- ``title`` = ``record.input``; ``vendor / product / version / update /
  target_sw`` = what the *reader* said (the first ``history`` value when
  L0 replaced a proposal, else the current value);
- ``canonical_vendor / canonical_product / part / cpe`` = the record's
  current values and its bound, validated CPE;
- ``rule`` = ``match.rule`` with ``M1B-range`` written as ``M1B`` (the M
  scale is uniform; the range fact stays in ``version_source``), plus
  ``rule_name``, ``match_similarity``, ``matched_cpe``, ``dice``,
  ``margin``, ``decision``, ``deprecated``, ``lookup_source``,
  ``needs_review``, ``review_reason``, ``version_source`` (``new`` is a
  cpe-ops value: pair known, version not in the dictionary),
  ``dictionary_source``;
- ``confidence`` = the record's minimum active-component confidence;
  ``stage`` = ``l0`` (or ``l2`` when a model answered); ``tokens_in/out``
  = the sum of ``enrichment.l2[].usage``; ``error`` = ``state_reason``
  for UNRESOLVED records; the agent columns are zero.

Zero records selected → error, nothing written.
"""

from __future__ import annotations

import csv
import io
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable

from cpegen.pipeline import RowResult
from cpegen.sampling import QUEUE_FIELDS
from cpegen.validator import validate_formatted_string
from cpegen.wfn import WFN, Logical

from .config import ACTIVE_COMPONENTS
from .records import RecordError, RecordStore, atomic_write_text, input_id_for
from .verdict import pipeline_version
from .ingest import public_origins
from .config import Settings

# docs/match-rules.md — mirrored from cpegen.matcher.RULE_NAMES, which is
# not on the frozen surface list (§2.2); eight labels, no logic.
RULE_NAMES = {
    "M1": "Perfect match", "M1A": "Accepted perfect match", "M1B": "New software version",
    "M1C": "New software CPE", "M2": "New product candidate", "M2B": "New vendor candidate",
    "M3": "Other candidates", "M4": "No dictionary match",
}
FIELDNAMES = list(asdict(RowResult(title="")).keys())


class ExportError(ValueError):
    """Nothing to export."""


def _reader_value(component: dict[str, Any] | None) -> str:
    if not component:
        return ""
    history = component.get("history") or []
    if history:
        first = history[0]
        return str(first.get("value") or "")
    return str(component.get("value") or "")


def _min_confidence(record: dict[str, Any]) -> float:
    values = [float((record.get(n) or {}).get("confidence") or 0.0)
              for n in ACTIVE_COMPONENTS if (record.get(n) or {}).get("value") is not None]
    return round(min(values), 2) if values else 0.0


def row_for(record: dict[str, Any]) -> RowResult:
    match = record.get("match") or {}
    rule = match.get("rule") or ""
    if rule == "M1B-range":
        rule = "M1B"
    version = record.get("version") or {}
    version_value = "" if version.get("value") in (None, "*") else str(version["value"])
    l2 = (record.get("enrichment") or {}).get("l2") or []
    tokens_in = sum(int((e.get("usage") or {}).get("in") or 0) for e in l2)
    tokens_out = sum(int((e.get("usage") or {}).get("out") or 0) for e in l2)
    review_reason = str(match.get("review_reason") or "")
    row = RowResult(
        title=record.get("input") or "",
        vendor=_reader_value(record.get("vendor")),
        product=_reader_value(record.get("product")),
        version=_reader_value(record.get("version")) if record.get("version", {}).get("history") else version_value,
        update=_reader_value(record.get("update")),
        target_sw=_reader_value(record.get("target_sw")),
        confidence=_min_confidence(record),
        cpe=record.get("cpe") or "",
        valid=bool(record.get("cpe")),
        validation_errors="",
        rule=rule,
        rule_name=RULE_NAMES.get(rule, ""),
        match_similarity=float(match.get("similarity") or 0.0),
        matched_cpe=str(match.get("matched_cpe") or ""),
        error=(str(record.get("state_reason") or "") if record.get("state") == "UNRESOLVED" else ""),
        stage="l2" if l2 else "l0",
        fast_rule="",
        agent_turns=0,
        note=str((record.get("product") or {}).get("note") or ""),
        latency_ms=0,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        canonical_vendor=str((record.get("vendor") or {}).get("value") or ""),
        canonical_product=str((record.get("product") or {}).get("value") or ""),
        part=str((record.get("part") or {}).get("value") or ""),
        dice=float(match.get("dice") or 0.0),
        margin=float(match.get("margin") or 0.0),
        decision=str(match.get("decision") or ""),
        deprecated=bool(match.get("deprecated") or False),
        lookup_source=str(match.get("lookup_source") or ""),
        needs_review=bool(review_reason),
        review_reason=review_reason,
        version_source=str(match.get("version_source") or ""),
        dictionary_source=str(match.get("dictionary_source") or ""),
    )
    if row.version == "*":
        row.version = ""
    return row


def write_results(path: Path | str, records: Iterable[dict[str, Any]], *,
                  origin: str | None = None, states: Iterable[str] | None = None) -> int:
    """Write ``results.csv`` for the selected records; returns the row
    count. Zero rows → :class:`ExportError`, nothing written."""
    wanted = set(states or [])
    rows: list[RowResult] = []
    for record in records:
        if origin and record.get("origin") != origin:
            continue
        if wanted and record.get("state") not in wanted:
            continue
        rows.append(row_for(record))
    if not rows:
        raise ExportError("export: zero records selected — nothing written")
    import io
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=FIELDNAMES, lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow(asdict(row))
    atomic_write_text(Path(path), buf.getvalue())
    return len(rows)


# ------------------------------------------------------------ export --gold


GOLD_FIELDS = QUEUE_FIELDS + ("cpe", "assisted", "pipeline_version", "accepted_as_is", "refs", "alternatives")
BLIND_FINAL_VERDICTS = ("annotated", "not_software")
BIAS_COMPONENTS = ("part", "vendor", "product", "version")
#: The contract (§10.2) calls this EDITABLE_GOLD: the comparison set
#: export --gold / bias_report read never grows even as cpeops.verdict.EDITABLE
#: grows to all eleven CPE attributes (F10.6) — it's the same tuple under
#: the name this module already used before that grew.
EDITABLE_GOLD = BIAS_COMPONENTS


def _alternatives_field(record: dict[str, Any] | None) -> str:
    """``relation=cpe`` pairs, space-separated (§10.2, D-20) — empty when
    the record has none or does not exist."""
    alts = (record or {}).get("alternatives") or []
    return " ".join(f"{a.get('relation')}={a.get('cpe')}" for a in alts)


def _load_record(store: RecordStore, title: str) -> dict[str, Any] | None:
    title = (title or "").strip()
    if not title:
        return None
    try:
        return store.load(input_id_for(title))
    except RecordError:
        return None


def gold_rows(queue_rows: list[dict[str, Any]], store: RecordStore) -> list[dict[str, Any]]:
    """One output row per ``queue_rows`` entry, file order preserved
    (ARCHITECTURE.md §11.14.6, contract §7). Pure function of the queue
    rows and the records store — no clock, no environment: two runs over
    the same inputs are byte-identical."""
    out: list[dict[str, Any]] = []
    for row in queue_rows:
        verdict = (row.get("verdict") or "").strip()
        result = {f: row.get(f, "") for f in QUEUE_FIELDS}
        if verdict in BLIND_FINAL_VERDICTS:
            result["cpe"] = row.get("cpe") or ""
            result["assisted"] = "false"
            result["pipeline_version"] = ""
            result["accepted_as_is"] = ""
            result["refs"] = ""
            result["alternatives"] = ""
            out.append(result)
            continue

        record = _load_record(store, row.get("title") or "")
        assisted = (record or {}).get("assisted")
        if record is not None and assisted:
            result["annotator"] = assisted.get("identity") or ""
            result["timestamp"] = assisted.get("at") or ""
            result["annotated_title"] = ""
            note = (assisted.get("note") or "").strip()
            if record.get("state") == "NOT_APPLICABLE":
                result["verdict"] = "not_software"
                result["cpe"] = ""
                reason = record.get("state_reason") or ""
                result["notes"] = f"{reason} | {note}" if (reason and note) else (reason or note)
            else:
                result["notes"] = note
                result["verdict"] = "annotated"
                cpe = record.get("cpe")
                if not cpe or not validate_formatted_string(cpe).ok:
                    raise ExportError(
                        f"export --gold: record {record.get('input_id')} ({row.get('title')!r}) "
                        f"has no valid bound cpe (I-1)")
                result["cpe"] = cpe
            result["assisted"] = "true"
            result["pipeline_version"] = str(assisted.get("pipeline_version") or "")
            result["accepted_as_is"] = "true" if assisted.get("accepted_as_is") else "false"
            result["refs"] = " ".join(assisted.get("refs") or [])
            result["alternatives"] = _alternatives_field(record)
        else:
            result["cpe"] = row.get("cpe") or ""
            result["assisted"] = ""
            result["pipeline_version"] = ""
            result["accepted_as_is"] = ""
            result["refs"] = ""
            result["alternatives"] = ""
        out.append(result)
    return out


@dataclass
class GoldSummary:
    total: int = 0
    blind_final: int = 0
    assisted: int = 0
    open: int = 0

    def to_text(self, out_path: str) -> str:
        return (f"export --gold: {self.total} row(s) -> {out_path} "
                f"(blind {self.blind_final}, assisted {self.assisted}, open {self.open})\n")


def read_queue_csv(path: Path | str) -> list[dict[str, Any]]:
    path = Path(path)
    if not path.is_file():
        raise ExportError(f"export: queue not found: {path}")
    with open(path, newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    if not rows:
        raise ExportError(f"export: {path}: zero rows")
    return rows


def write_gold(path: Path | str, queue_path: Path | str, store: RecordStore) -> GoldSummary:
    """Write ``GOLD_FIELDS`` for every row of ``queue_path`` (§7). Idempotent
    by construction: two runs over the same queue and records are
    byte-identical."""
    rows = read_queue_csv(queue_path)
    gold = gold_rows(rows, store)
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=GOLD_FIELDS, lineterminator="\n")
    writer.writeheader()
    summary = GoldSummary(total=len(gold))
    for row in gold:
        writer.writerow({f: row.get(f, "") for f in GOLD_FIELDS})
        if row["assisted"] == "false":
            summary.blind_final += 1
        elif row["assisted"] == "true":
            summary.assisted += 1
        else:
            summary.open += 1
    atomic_write_text(Path(path), buf.getvalue())
    return summary


def _wfn_value(wfn: WFN, name: str) -> str:
    value = getattr(wfn, name)
    if value is Logical.ANY:
        return "*"
    if value is Logical.NA:
        return "-"
    return str(value)


def _ratio(n: int, d: int) -> float:
    return round(n / d, 4) if d else 0.0


def bias_report(queue_rows: list[dict[str, Any]], store: RecordStore) -> dict[str, Any]:
    """Aggregates only (I-13): blind-lane agreement between the human
    answer and the pipeline's own proposal, and the assisted lane's
    accept-as-is / edit rates (contract §7, ARCHITECTURE.md §11.14.6)."""
    blind_agree = {c: 0 for c in BIAS_COMPONENTS}
    compared = exact_triple = 0
    skipped_no_record = skipped_no_cpe = 0
    n_annotated_blind = n_not_software_blind = 0
    by_record_state: dict[str, int] = {}

    n_annotated_assisted = n_not_software_assisted = accepted_as_is = 0
    edit_counts = {c: 0 for c in BIAS_COMPONENTS}

    for row in queue_rows:
        verdict = (row.get("verdict") or "").strip()
        record = _load_record(store, row.get("title") or "")

        if verdict == "annotated":
            n_annotated_blind += 1
            cpe = (row.get("cpe") or "").strip()
            if record is None:
                skipped_no_record += 1
            elif not cpe:
                skipped_no_cpe += 1
            else:
                human = WFN.unbind(cpe)
                agrees = {}
                for c in BIAS_COMPONENTS:
                    hv = _wfn_value(human, c)
                    pv = (record.get(c) or {}).get("value")
                    if c == "version" and pv is None:
                        pv = "*"
                    agrees[c] = hv == pv
                    if agrees[c]:
                        blind_agree[c] += 1
                compared += 1
                if agrees["vendor"] and agrees["product"] and agrees["version"]:
                    exact_triple += 1
                state = record.get("state") or ""
                by_record_state[state] = by_record_state.get(state, 0) + 1
        elif verdict == "not_software":
            n_not_software_blind += 1

        if record is not None and record.get("assisted"):
            if record.get("state") == "NOT_APPLICABLE":
                n_not_software_assisted += 1
            else:
                n_annotated_assisted += 1
                if record["assisted"].get("accepted_as_is"):
                    accepted_as_is += 1
                for c in BIAS_COMPONENTS:
                    source = (record.get(c) or {}).get("source") or ""
                    if source.startswith("human:"):
                        edit_counts[c] += 1

    agreement = {c: _ratio(blind_agree[c], compared) for c in BIAS_COMPONENTS}
    agreement["exact_triple"] = _ratio(exact_triple, compared)
    accept_as_is_rate = _ratio(accepted_as_is, n_annotated_assisted)
    edit_rate = {c: _ratio(edit_counts[c], n_annotated_assisted) for c in BIAS_COMPONENTS}

    return {
        "queue": "",
        "pipeline_version": pipeline_version(),
        "blind": {
            "n_annotated": n_annotated_blind, "n_not_software": n_not_software_blind,
            "compared": compared, "skipped_no_record": skipped_no_record,
            "skipped_no_cpe": skipped_no_cpe, "agreement": agreement,
            "by_record_state": by_record_state,
        },
        "assisted": {
            "n_annotated": n_annotated_assisted, "n_not_software": n_not_software_assisted,
            "accept_as_is_rate": accept_as_is_rate, "edit_rate": edit_rate,
        },
        "anchoring_gap": round(accept_as_is_rate - agreement["exact_triple"], 4),
    }


def write_bias_report(path: Path | str, queue_rows: list[dict[str, Any]], store: RecordStore,
                      queue_name: str = "") -> dict[str, Any]:
    report = bias_report(queue_rows, store)
    report["queue"] = queue_name
    atomic_write_text(Path(path), json.dumps(report, ensure_ascii=False, indent=1, sort_keys=False) + "\n")
    return report


# --------------------------------------------------------- export --format nvd-xml

import xml.sax.saxutils as _saxutils

NVD_XML_NS = "http://cpe.mitre.org/dictionary/2.0"
NVD_XML_CPE23_NS = "http://scap.nist.gov/schema/cpe-extension/2.3"
NVD_XML_META_NS = "http://scap.nist.gov/schema/cpe-dictionary-metadata/0.2"


def _xml_escape(text: str) -> str:
    return _saxutils.escape(text, {'"': "&quot;"})


def write_nvd_xml(out_path: Path | str, custom_paths: Iterable[Path], custom_schema: dict[str, Any],
                  *, settings: "Settings | None" = None,
                  repo_root: Path | None = None) -> int:
    """``cpeops export --format nvd-xml`` (contract section 8). Entries
    sorted by ``cpeName``; idempotent (no generator timestamp, no clock
    read anywhere in this function -- ``modification-date`` is the
    entry's own ``published_at``). Zero entries selected is an error and
    nothing is written (I-4). I-13: refuses to write titles from a
    non-public origin into a path inside ``repo_root`` (the same guard
    as ``cpeops ingest``)."""
    from .dictionaries import load_custom

    allowed = public_origins(settings) if settings is not None else ("rawTFM", "rawPC", "rnd")
    entries: list[dict[str, Any]] = []
    for path in custom_paths:
        if not Path(path).is_file():
            continue
        cd = load_custom(path, custom_schema)
        entries.extend(cd.entries)
    if not entries:
        raise ExportError("export --format nvd-xml: zero entries selected -- nothing written")

    out_path = Path(out_path)
    if repo_root is not None:
        try:
            out_path.resolve().relative_to(Path(repo_root).resolve())
            tracked = True
        except ValueError:
            tracked = False
        if tracked:
            allowed_lower = {o.lower() for o in allowed}
            offending = [e["origin"] for e in entries if str(e.get("origin") or "").lower() not in allowed_lower]
            if offending:
                raise ExportError(
                    f"export --format nvd-xml: origin(s) {sorted(set(offending))} not in "
                    f"public_origins {allowed}, and {out_path} is inside the repository "
                    "(tracked); pass --out with a path outside the repo (I-13)")

    entries = sorted(entries, key=lambda e: e["cpeName"])
    lines = ['<?xml version="1.0" encoding="UTF-8"?>',
            f'<cpe-list xmlns="{NVD_XML_NS}" xmlns:cpe-23="{NVD_XML_CPE23_NS}" '
            f'xmlns:meta="{NVD_XML_META_NS}">']
    for e in entries:
        title = _xml_escape(e.get("title") or e["cpeName"])
        deprecated = "true" if e.get("deprecated") else "false"
        lines.append(f'  <cpe-item name="{_xml_escape(e["cpeName"])}" deprecated="{deprecated}">')
        lines.append(f'    <title xml:lang="en-US">{title}</title>')
        lines.append(f'    <meta:item-metadata nvd-id="{_xml_escape(e["cpeNameId"])}" status="FINAL" '
                     f'modification-date="{_xml_escape(str(e.get("published_at") or ""))}"/>')
        lines.append(f'    <cpe-23:cpe23-item name="{_xml_escape(e["cpeName"])}"/>')
        lines.append('  </cpe-item>')
    lines.append('</cpe-list>')
    text = "\n".join(lines) + "\n"
    atomic_write_text(out_path, text)
    return len(entries)


__all__ = ["ExportError", "FIELDNAMES", "RULE_NAMES", "row_for", "write_results",
           "EDITABLE_GOLD", "GOLD_FIELDS", "GoldSummary", "bias_report", "gold_rows", "read_queue_csv",
           "write_bias_report", "write_gold", "write_nvd_xml"]
