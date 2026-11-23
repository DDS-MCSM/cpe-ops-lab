"""Custom dictionaries in JSON Lines (ARCHITECTURE.md §3.1, §6.6, §11.1).

``dictionaries/custom/<origin>.jsonl`` holds one entry per line whose
first four keys are exactly the official snapshot's record shape
(``cpeName, cpeNameId, title, deprecated``); the rest is provenance. The
entries feed :meth:`cpegen.dictionary.LocalDictionary.from_entries` as
:class:`cpegen.nvd.DictEntry` rows, so clean+Dice, aliases and margins
apply to a custom layer exactly as to the NVD snapshot — never a smaller
reimplementation (same principle as ``from_nie`` today).

Write authority (``states.yml``): only ``cpeops ingest`` writes these
files. This module provides the writer (:func:`append_entry`) and the
one-shot migration of the legacy NIE CSV (:func:`migrate_nie`); the
ingest of VALIDATED records is session 5.

Loading is strict: a malformed line is a corruption of a file only our
code writes, so it raises instead of being skipped.
"""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from cpegen.dictionary import LocalDictionary, NIERecord, load_nie_records
from cpegen.nvd import DictEntry
from cpegen.validator import validate_formatted_string

from . import schema as cs
from .records import utc_now

CUSTOM_ID_PREFIX = "custom"
ENTRY_KEYS = ("cpeName", "cpeNameId", "title", "deprecated", "superseded_by", "origin",
              "case", "record", "validated_by", "validated_at", "published_at",
              "evidence", "notes", "motivating_titles", "migrated_from")


class CustomDictionaryError(ValueError):
    """A custom dictionary file is malformed, or a write would corrupt it."""


@dataclass
class CustomDictionary:
    """One ``<origin>.jsonl`` file, loaded and schema-checked."""

    path: Path
    entries: list[dict[str, Any]]

    @property
    def origin(self) -> str:
        return self.entries[0]["origin"] if self.entries else self.path.stem

    def cpe_names(self) -> set[str]:
        return {e["cpeName"] for e in self.entries}

    def dict_entries(self) -> list[DictEntry]:
        return entries_to_dict_entries(self.entries)

    def layer(self, build_index: bool = True) -> LocalDictionary:
        """The custom layer, through the exact same machinery as the NVD."""
        return LocalDictionary.from_entries(self.dict_entries(), build_index=build_index)

    def has_cpe(self, cpe: str) -> bool:
        return cpe in self.cpe_names()


def load_custom_schema(path: Path | str) -> dict[str, Any]:
    return cs.load_schema(path)


def validate_entry(entry: dict[str, Any], schema: dict[str, Any]) -> list[str]:
    """Schema + ABNF: an entry is only as good as its CPE."""
    problems = [str(e) for e in cs.validate(entry, schema)]
    cpe = entry.get("cpeName")
    if isinstance(cpe, str):
        result = validate_formatted_string(cpe)
        if not result.ok:
            problems.append(f"cpeName fails the validator: {'; '.join(result.errors[:2])}")
    superseded = entry.get("superseded_by")
    if isinstance(superseded, str) and not validate_formatted_string(superseded).ok:
        problems.append("superseded_by fails the validator")
    return problems


def load_custom(path: Path | str, schema: dict[str, Any]) -> CustomDictionary:
    path = Path(path)
    if not path.is_file():
        raise CustomDictionaryError(f"missing custom dictionary {path}")
    entries: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    seen_ids: set[str] = set()
    with open(path, encoding="utf-8") as fh:
        for n, raw in enumerate(fh, 1):
            raw = raw.strip()
            if not raw:
                continue
            try:
                entry = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise CustomDictionaryError(f"{path}:{n}: not JSON ({exc})") from exc
            if not isinstance(entry, dict):
                raise CustomDictionaryError(f"{path}:{n}: not an object")
            problems = validate_entry(entry, schema)
            if problems:
                raise CustomDictionaryError(f"{path}:{n}: {'; '.join(problems[:3])}")
            if entry["cpeName"] in seen_names:
                raise CustomDictionaryError(f"{path}:{n}: duplicate cpeName {entry['cpeName']}")
            if entry["cpeNameId"] in seen_ids:
                raise CustomDictionaryError(f"{path}:{n}: duplicate cpeNameId {entry['cpeNameId']}")
            seen_names.add(entry["cpeName"])
            seen_ids.add(entry["cpeNameId"])
            entries.append(entry)
    return CustomDictionary(path, entries)


def entries_to_dict_entries(entries: Iterable[dict[str, Any]]) -> list[DictEntry]:
    return [DictEntry(cpe_name=e["cpeName"], cpe_name_id=e["cpeNameId"],
                      title=e["title"], deprecated=bool(e["deprecated"]))
            for e in entries]


def next_cpe_name_id(origin: str, existing: Iterable[dict[str, Any]]) -> str:
    prefix = f"{CUSTOM_ID_PREFIX}:{origin}:"
    highest = 0
    for e in existing:
        cid = str(e.get("cpeNameId", ""))
        if cid.startswith(prefix):
            try:
                highest = max(highest, int(cid[len(prefix):]))
            except ValueError:
                continue
    return f"{prefix}{highest + 1:06d}"


def dumps_entry(entry: dict[str, Any]) -> str:
    ordered = {k: entry[k] for k in ENTRY_KEYS if k in entry}
    ordered.update({k: v for k, v in entry.items() if k not in ordered})
    return json.dumps(ordered, ensure_ascii=False) + "\n"


def append_entry(path: Path | str, entry: dict[str, Any], schema: dict[str, Any]) -> None:
    """Append one validated entry; refuse duplicates. Only ingest calls this."""
    path = Path(path)
    problems = validate_entry(entry, schema)
    if problems:
        raise CustomDictionaryError("entry invalid: " + "; ".join(problems[:3]))
    if path.is_file():
        current = load_custom(path, schema)
        if entry["cpeName"] in current.cpe_names():
            raise CustomDictionaryError(f"{path}: {entry['cpeName']} already present")
        if any(e["cpeNameId"] == entry["cpeNameId"] for e in current.entries):
            raise CustomDictionaryError(f"{path}: id {entry['cpeNameId']} already used")
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(dumps_entry(entry))


# ------------------------------------------------------------- migration

def _iso_z(value: str) -> str:
    """``2026-08-15T01:18:30+00:00`` -> ``2026-08-15T01:18:30Z``; other
    forms are kept as written (the schema's ``format`` is informative)."""
    value = value.strip()
    if value.endswith("+00:00"):
        return value[:-6] + "Z"
    return value


def entry_from_nie(rec: NIERecord, cpe_name_id: str, *, published_at: str,
                   migrated_from: str | None) -> dict[str, Any]:
    titles = [t.strip() for t in rec.motivating_titles.split(";") if t.strip()]
    return {
        "cpeName": rec.cpe,
        "cpeNameId": cpe_name_id,
        "title": titles[0] if titles else rec.cpe,
        "deprecated": False,
        "superseded_by": None,
        "origin": rec.origin,
        "case": None,
        "record": None,
        "validated_by": rec.human_identity,
        "validated_at": _iso_z(rec.timestamp),
        "published_at": published_at,
        "evidence": [],
        "notes": rec.evidence or None,
        "motivating_titles": titles,
        "migrated_from": migrated_from,
    }


def migrate_nie(csv_path: Path | str, jsonl_path: Path | str, schema: dict[str, Any],
                *, force: bool = False, now: datetime | None = None,
                origin: str | None = None,
                migrated_from: str | None = None) -> list[dict[str, Any]]:
    """One-shot NIE CSV -> JSONL. Refuses to overwrite unless ``force``;
    zero valid rows is an error and writes nothing."""
    csv_path, jsonl_path = Path(csv_path), Path(jsonl_path)
    if not csv_path.is_file():
        raise CustomDictionaryError(f"missing NIE csv {csv_path}")
    if jsonl_path.exists() and not force:
        raise CustomDictionaryError(f"{jsonl_path} exists; pass --force to overwrite")
    records = load_nie_records(csv_path)   # drops ABNF-invalid rows (cpegen behaviour)
    if not records:
        raise CustomDictionaryError(f"{csv_path}: no valid NIE rows — nothing written")
    with open(csv_path, encoding="utf-8", newline="") as fh:
        data_rows = sum(1 for row in csv.reader(fh) if any(c.strip() for c in row)) - 1
    if data_rows != len(records):
        raise CustomDictionaryError(
            f"{csv_path}: {data_rows - len(records)} row(s) dropped by the validator; "
            "fix the CSV instead of migrating a subset")
    published = utc_now(now)
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for rec in records:
        if rec.cpe in seen:
            raise CustomDictionaryError(f"{csv_path}: duplicate cpe {rec.cpe}")
        seen.add(rec.cpe)
        rec_origin = origin or rec.origin or "motherhacker"
        if rec_origin != rec.origin and rec.origin:
            rec = NIERecord(rec.cpe, rec_origin, rec.human_identity, rec.timestamp,
                            rec.evidence, rec.motivating_titles)
        entry = entry_from_nie(rec, next_cpe_name_id(rec_origin, entries),
                               published_at=published,
                               migrated_from=migrated_from or csv_path.name)
        problems = validate_entry(entry, schema)
        if problems:
            raise CustomDictionaryError(f"{csv_path}: {rec.cpe}: {'; '.join(problems[:3])}")
        entries.append(entry)
    origins = {e["origin"] for e in entries}
    if len(origins) != 1:
        raise CustomDictionaryError(f"{csv_path}: mixed origins {sorted(origins)}; "
                                    "one file per origin (pass --origin to force)")
    jsonl_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = jsonl_path.with_name(jsonl_path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        for entry in entries:
            fh.write(dumps_entry(entry))
    tmp.replace(jsonl_path)
    return entries
