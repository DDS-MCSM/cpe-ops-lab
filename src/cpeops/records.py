"""Per-input records — the unit of everything in cpe-ops (ARCHITECTURE.md §3.3, §6.1).

A record is one JSON file, ``data/records/<input_id>.json``, validated
against ``lib/schemas/component.schema.json`` on every write. Nothing
else is shared between pipeline stages; nothing is ever written half:
writes go to a ``.tmp`` sibling and ``os.replace`` it into place.

``input_id``
    ``sha1(clean(input))[:16]`` where ``clean`` is
    :func:`cpegen.matcher.clean` (the Python twin of ``apoc.text.clean``).
    Decision (session 1, 2026-08-22): the identity is computed on the
    *cleaned raw input only* — alias expansion (§4.1) runs afterwards and
    is recorded in the record, never in the key. ARCHITECTURE.md §3.3
    says "clean applied after alias expansion"; that would make the same
    inventory title change identity every time ``data/aliases.yml``
    grows, and the search cache (keyed by ``input_id``) would miss. The
    stable key keeps "identical titles share work" true across alias
    edits.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from cpegen.matcher import clean

from . import schema as cs
from .config import ACTIVE_COMPONENTS, ALL_COMPONENTS

SCHEMA_VERSION = 1
INPUT_KINDS = ("title", "vendor_product_version", "cve")


class RecordError(ValueError):
    """A record is invalid against the schema or cannot be stored."""


def utc_now(now: datetime | None = None) -> str:
    """ISO-8601 UTC with second precision and a ``Z`` suffix."""
    dt = now or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def input_id_for(text: str) -> str:
    """Stable identity of an input: ``sha1(clean(text))[:16]``."""
    return hashlib.sha1(clean(text).encode("utf-8")).hexdigest()[:16]


def empty_component() -> dict[str, Any]:
    """A component nobody has determined yet (PENDING record)."""
    return {"value": None, "source": None, "confidence": 0.0, "evidence": None}


def new_record(text: str, *, origin: str, input_kind: str = "title",
               now: datetime | None = None) -> dict[str, Any]:
    """A PENDING record for ``text``. Raises on empty input or origin."""
    text = text.strip()
    if not text:
        raise RecordError("empty input")
    if not origin or not origin.strip():
        raise RecordError("origin is required (rawTFM, rawPC, <client>)")
    if input_kind not in INPUT_KINDS:
        raise RecordError(f"input_kind must be one of {INPUT_KINDS}, got {input_kind!r}")
    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "input_id": input_id_for(text),
        "input": text,
        "input_kind": input_kind,
        "origin": origin.strip(),
        "normalized": clean(text),
        "state": "PENDING",
        "state_reason": None,
    }
    for name in ACTIVE_COMPONENTS:
        record[name] = empty_component()
    record.update({"cpe": None, "match": None, "candidates": [], "proposal": None,
                   "rubric": None, "enrichment": {}, "updated_at": utc_now(now)})
    return record


def components_of(record: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Every component object present on the record, keyed by attribute."""
    return {name: record[name] for name in ALL_COMPONENTS
            if isinstance(record.get(name), dict)}


def cpe_under_test(record: dict[str, Any], target_state: str | None = None) -> str | None:
    """The CPE a guard must validate: ``record.cpe`` for RESOLVED, the
    proposal's CPE for candidate/validation states, else whichever exists."""
    proposal = record.get("proposal") or {}
    if target_state == "RESOLVED":
        return record.get("cpe")
    return proposal.get("cpe") or record.get("cpe")


_REPLACE_RETRIES = 20
_REPLACE_BACKOFF_S = 0.025
_REPLACE_BACKOFF_CAP_S = 0.2


def atomic_write_text(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` via a temporary sibling + ``os.replace``.

    F-33: on Windows, ``os.replace`` can raise ``PermissionError`` when
    another process/thread has ``path`` open for reading at that instant
    (observed live: the Today server's 2.5 s ``/api/jobs`` poll racing a
    batch's job-file rewrite) -- retried with a short exponential backoff
    instead of failing the whole batch."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    delay = _REPLACE_BACKOFF_S
    for attempt in range(_REPLACE_RETRIES):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == _REPLACE_RETRIES - 1:
                raise
            time.sleep(delay)
            delay = min(delay * 2, _REPLACE_BACKOFF_CAP_S)


def dumps(record: dict[str, Any]) -> str:
    return json.dumps(record, ensure_ascii=False, indent=1, sort_keys=False) + "\n"


@dataclass
class RecordStore:
    """``data/records/`` as a store: load, save (validated, atomic), iterate."""

    directory: Path
    schema: dict[str, Any]

    @classmethod
    def open(cls, directory: Path | str, schema_path: Path | str) -> "RecordStore":
        return cls(Path(directory), cs.load_schema(schema_path))

    def path_for(self, input_id: str) -> Path:
        return self.directory / f"{input_id}.json"

    def exists(self, input_id: str) -> bool:
        return self.path_for(input_id).is_file()

    def validate(self, record: dict[str, Any]) -> list[cs.ValidationError]:
        return cs.validate(record, self.schema)

    def load(self, input_id: str) -> dict[str, Any]:
        path = self.path_for(input_id)
        if not path.is_file():
            raise RecordError(f"no record {input_id} in {self.directory}")
        with open(path, encoding="utf-8") as fh:
            try:
                record = json.load(fh)
            except json.JSONDecodeError as exc:
                raise RecordError(f"{path}: not JSON ({exc})") from exc
        if not isinstance(record, dict) or record.get("input_id") != input_id:
            raise RecordError(f"{path}: input_id mismatch or not an object")
        return record

    def save(self, record: dict[str, Any], *, now: datetime | None = None) -> Path:
        """Validate, stamp ``updated_at``, write atomically. Never writes an
        invalid record — the schema is the gate, not a warning."""
        record["updated_at"] = utc_now(now)
        errors = self.validate(record)
        if errors:
            raise RecordError("record %s is invalid: %s" % (
                record.get("input_id"), "; ".join(str(e) for e in errors[:5])))
        path = self.path_for(record["input_id"])
        atomic_write_text(path, dumps(record))
        return path

    def ids(self) -> list[str]:
        if not self.directory.is_dir():
            return []
        return sorted(p.stem for p in self.directory.glob("*.json"))

    def iter_records(self) -> Iterator[dict[str, Any]]:
        for input_id in self.ids():
            yield self.load(input_id)

    def __len__(self) -> int:
        return len(self.ids())
