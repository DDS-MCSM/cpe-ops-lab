"""cpeops.ingest -- publish VALIDATED records into a custom dictionary (contract 7).

Per record, in the exact order of contract 7 (the order IS the contract:
what makes "never a half-published state" true, ARCHITECTURE.md 4.7):

1. refuse unless ``record.state == VALIDATED`` and ``record.cpe`` is valid
2. the I-13 guard: a tracked target file may only carry a public origin
3. duplicate guard against the custom files and the official snapshot
4. build the entry (contract 7.6)
5. append it (schema-validated, atomic)
6. rebuild the index and verify it returns the CPE
7. only then ``Tracker.transition(..., "PUBLISHED", actor="ingest", ...)``
8. only after PUBLISHED, append the alias to ``data/aliases.yml``

If step 6 fails after step 5, the record stays VALIDATED with the entry
already appended -- ``audit --integrity`` (``ingest_provenance``) reports
that state honestly; this module never tries to roll back the JSONL.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cpegen.dictionary import LocalDictionary
from cpegen.validator import validate_formatted_string
from cpegen.wfn import WFN, bind_component

from .config import Paths, Settings
from .dictionaries import (CustomDictionaryError, append_entry, load_custom, load_custom_schema,
                           next_cpe_name_id)
from .records import RecordError, RecordStore, atomic_write_text, utc_now
from .tracker import Tracker, TrackerError, TransitionRefused, read_history

DEFAULT_PUBLIC_ORIGINS = ("rawTFM", "rawPC", "rnd")


class IngestError(ValueError):
    """A record cannot be ingested as asked -- nothing was written."""


@dataclass
class IngestResult:
    input_id: str
    ok: bool
    message: str
    entry: "dict[str, Any] | None" = None
    dry_run: bool = False


def public_origins(settings: Settings) -> tuple[str, ...]:
    raw = (settings.section("ingest") or {}).get("public_origins")
    if raw is None:
        return DEFAULT_PUBLIC_ORIGINS
    return tuple(str(o) for o in raw)


def _under(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _validated_stamp(history_path: Path, input_id: str) -> "tuple[str, str] | None":
    """(identity, at) of the most recent CANDIDATE -> VALIDATED line for
    ``input_id`` -- the human's timestamp, never ``utc_now()`` (contract
    7.4: provenance, not the ingest clock)."""
    try:
        lines = read_history(history_path)
    except TrackerError:
        return None
    stamp = None
    for h in lines:
        if h.get("input_id") == input_id and h.get("from") == "CANDIDATE" and h.get("to") == "VALIDATED":
            stamp = (str(h.get("identity") or ""), str(h.get("at") or ""))
    return stamp


def _verified_evidence(record: "dict[str, Any]") -> "list[dict[str, Any]]":
    out = []
    for name in ("vendor", "product"):
        for item in ((record.get(name) or {}).get("evidence")) or []:
            if item.get("verified"):
                out.append(item)
    return out


def build_entry(record: "dict[str, Any]", origin: str, existing: "list[dict[str, Any]]",
                history_path: Path, *, now=None) -> "dict[str, Any]":
    stamp = _validated_stamp(history_path, record["input_id"])
    if stamp is None:
        raise IngestError(f"{record['input_id']}: no CANDIDATE -> VALIDATED line in history.jsonl")
    validated_by, validated_at = stamp
    return {
        "cpeName": record["cpe"], "cpeNameId": next_cpe_name_id(origin, existing),
        "title": record["input"], "deprecated": False, "superseded_by": None,
        "origin": origin, "case": (record.get("proposal") or {}).get("case"),
        "record": record["input_id"], "validated_by": validated_by, "validated_at": validated_at,
        "published_at": utc_now(now), "evidence": _verified_evidence(record), "notes": None,
        "motivating_titles": [record["input"]], "migrated_from": None,
    }


# ------------------------------------------------------- data/aliases.yml

ALIASES_HEADER = "version: 1\n"


def _yaml_scalar(value: Any) -> str:
    if value is None:
        return "null"
    text = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{text}"'


def _yaml_flow_entry(entry: "dict[str, Any]", keys: tuple[str, ...]) -> str:
    parts = [f"{k}: {_yaml_scalar(entry[k])}" for k in keys if k in entry]
    return "{" + ", ".join(parts) + "}"


ALIAS_TITLE_KEYS = ("alias", "vendor", "product", "part", "validated_by", "at", "record")


def load_aliases(path: Path) -> "dict[str, Any]":
    if not path.is_file():
        return {"version": 1, "vendors": [], "titles": []}
    from . import yamlish
    data = yamlish.load(path)
    if not isinstance(data, dict):
        return {"version": 1, "vendors": [], "titles": []}
    data.setdefault("vendors", [])
    data.setdefault("titles", [])
    return data


def render_aliases(data: "dict[str, Any]") -> str:
    lines = [f"version: {data.get('version', 1)}", "vendors:"]
    vendors = data.get("vendors") or []
    if not vendors:
        lines[-1] = "vendors: []"
    else:
        for v in vendors:
            keys = ("alias", "vendor", "validated_by", "at", "evidence")
            lines.append("  - " + _yaml_flow_entry(v, keys))
    titles = data.get("titles") or []
    if not titles:
        lines.append("titles: []")
    else:
        lines.append("titles:")
        for t in titles:
            lines.append("  - " + _yaml_flow_entry(t, ALIAS_TITLE_KEYS))
    return "\n".join(lines) + "\n"


def append_alias_title(path: Path, entry: "dict[str, Any]") -> bool:
    """Append under ``titles:``, skipping an identical alias already
    there (contract 7.8). Returns ``True`` when written."""
    data = load_aliases(path)
    for existing in data.get("titles") or []:
        if all(existing.get(k) == entry.get(k) for k in ("alias", "vendor", "product", "part")):
            return False
    data.setdefault("titles", []).append(entry)
    atomic_write_text(path, render_aliases(data))
    return True


# --------------------------------------------------------------- ingest

def ingest_record(record: "dict[str, Any]", *, paths: Paths, settings: Settings, tracker: Tracker,
                  schema: "dict[str, Any]", origin: str, out: "Path | None" = None,
                  official: "LocalDictionary | None" = None, dry_run: bool = False,
                  now=None) -> IngestResult:
    input_id = record["input_id"]
    if record.get("state") != "VALIDATED":
        raise IngestError(f"{input_id}: state is {record.get('state')}, not VALIDATED")
    cpe = record.get("cpe")
    if not cpe or not validate_formatted_string(cpe).ok:
        raise IngestError(f"{input_id}: record.cpe {cpe!r} is not a valid CPE")

    target = Path(out) if out else (paths.custom_dir / f"{origin}.jsonl")
    allowed = public_origins(settings)
    tracked = _under(target, paths.root)
    if tracked and record.get("origin") not in allowed:
        raise IngestError(
            f"{input_id}: origin {record.get('origin')!r} is not in ingest.public_origins {allowed} "
            f"and {target} is inside the repository (tracked); pass --out with a path outside the repo")

    existing = load_custom(target, schema).entries if target.is_file() else []
    for e in existing:
        if e.get("cpeName") == cpe:
            raise IngestError(f"{input_id}: {cpe} already present in {target} (custom_duplicates)")
    if official is not None:
        try:
            wfn = WFN.unbind(cpe)
            vendor, product = bind_component(wfn.vendor), bind_component(wfn.product)
            if any(e.cpe_name == cpe for e in official.entries_for_pair(vendor, product)):
                raise IngestError(f"{input_id}: {cpe} already present in the official snapshot")
        except ValueError:
            pass

    entry = build_entry(record, origin, existing, paths.history, now=now)
    if dry_run:
        return IngestResult(input_id, True, f"dry-run: would append {entry['cpeName']} -> {target}",
                            entry=entry, dry_run=True)

    try:
        append_entry(target, entry, schema)
    except CustomDictionaryError as exc:
        raise IngestError(f"{input_id}: {exc}") from exc

    written = load_custom(target, schema)
    if not written.has_cpe(cpe):
        return IngestResult(input_id, False,
                            f"{input_id}: entry appended to {target} but the index does not return {cpe} "
                            f"(half-published; record stays VALIDATED)", entry=entry)

    try:
        tracker.transition(record, "PUBLISHED", actor="ingest",
                           reason=None, ctx={"index_has_cpe": lambda c: written.has_cpe(c)}, now=now)
    except TransitionRefused as exc:
        return IngestResult(input_id, False,
                            f"{input_id}: entry appended to {target} but PUBLISHED refused: {exc} "
                            f"(half-published; record stays VALIDATED)", entry=entry)

    aliases_path = paths.aliases_yml
    alias_tracked = _under(aliases_path, paths.root)
    if not (alias_tracked and record.get("origin") not in allowed):
        alias_entry = {
            "alias": record.get("normalized"), "vendor": (record.get("vendor") or {}).get("value"),
            "product": (record.get("product") or {}).get("value"), "part": (record.get("part") or {}).get("value"),
            "validated_by": entry["validated_by"], "at": entry["validated_at"], "record": input_id,
        }
        append_alias_title(aliases_path, alias_entry)

    return IngestResult(input_id, True, f"{input_id}: PUBLISHED {cpe} -> {target}", entry=entry)


__all__ = ["DEFAULT_PUBLIC_ORIGINS", "IngestError", "IngestResult", "append_alias_title",
           "build_entry", "ingest_record", "load_aliases", "public_origins", "render_aliases"]
