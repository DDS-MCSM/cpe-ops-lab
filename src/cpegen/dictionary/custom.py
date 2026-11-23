"""Custom-dictionary entries: the NIE records (F10.8 split of ``dictionary.py``).

WP2 (docs/reader-league-spec.md §3, §6.3): three
dictionary layers, consulted NVD -> MotherHacker -> per-origin custom.
The NVD layer is the snapshot built by :mod:`.build`; MotherHacker and
per-origin are both small CSVs of NIE records loaded through the same
class (:meth:`cpegen.dictionary.LocalDictionary.from_nie`) — a NIE is
never a second kind of dictionary, just a different source of entries.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from ..nvd import DictEntry
from ..validator import validate_formatted_string

NIE_FIELDS = ("cpe", "origin", "human_identity", "timestamp", "evidence",
             "motivating_titles")


@dataclass(frozen=True)
class NIERecord:
    """One custom-dictionary entry: a CPE that does not exist at the NVD.

    Minted by the NIE ceremony (§6.3): a human and the notary agree the
    CPE is well-formed and correct for this title, even though no
    official dictionary lists it. Every field here is what the ceremony
    records — never a silent alta:

    - ``cpe``: the full, ABNF-valid CPE 2.3 formatted string.
    - ``origin``: which inventory earned it (``motherhacker`` for the
      community layer, or the client/origin name for a per-origin one).
    - ``human_identity``: who signed off (N11 — auditability, never
      anonymous).
    - ``timestamp``: when.
    - ``evidence``: short free-text summary of what was shown (candidates
      considered and discarded, ranges checked, etc).
    - ``motivating_titles``: the raw title(s) that earned this NIE,
      ``;``-joined — what a future audit replays first.
    """

    cpe: str
    origin: str
    human_identity: str
    timestamp: str
    evidence: str = ""
    motivating_titles: str = ""


def load_nie_records(path: Path | str) -> list[NIERecord]:
    """Read a custom-dictionary CSV (header = :data:`NIE_FIELDS`).

    A malformed CPE (failing the ABNF validator) is dropped, never
    silently trusted — the "L'LLM proposa, el codi valida" invariant
    holds for every dictionary layer, not only the NVD one. Missing
    optional columns default to ``""``.
    """
    path = Path(path)
    records: list[NIERecord] = []
    with open(path, newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            cpe = (row.get("cpe") or "").strip()
            if not cpe or not validate_formatted_string(cpe).ok:
                continue
            records.append(NIERecord(
                cpe=cpe,
                origin=row.get("origin") or "",
                human_identity=row.get("human_identity") or "",
                timestamp=row.get("timestamp") or "",
                evidence=row.get("evidence") or "",
                motivating_titles=row.get("motivating_titles") or ""))
    return records


def write_nie_record(path: Path | str, record: NIERecord) -> None:
    """Append one NIE to a custom-dictionary CSV, creating it (with a
    header) if it does not exist yet.

    WP2 only needs the schema and the reader above; WP5 (the human loop)
    is the caller that actually mints NIEs at review time — kept here,
    not duplicated, so the write side never drifts from :data:`NIE_FIELDS`.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    is_new = not path.exists()
    with open(path, "a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=NIE_FIELDS)
        if is_new:
            writer.writeheader()
        writer.writerow({f: getattr(record, f) for f in NIE_FIELDS})


def _entries_from_nie(records: "Iterable[NIERecord]") -> list[DictEntry]:
    """NIE records -> :class:`DictEntry` rows, the shape ``from_entries``
    (and therefore the whole lookup stack) already knows how to index."""
    entries = []
    for i, rec in enumerate(records):
        title = (rec.motivating_titles.split(";")[0].strip()
                if rec.motivating_titles else rec.cpe)
        entries.append(DictEntry(cpe_name=rec.cpe,
                                 cpe_name_id=f"nie:{rec.origin}:{i}",
                                 title=title, deprecated=False))
    return entries
