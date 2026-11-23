"""Offline integrity checks — ``cpeops audit --integrity`` (ARCHITECTURE.md §6.9).

Runs without network and fails hard (exit 1, nothing written) when any
check finds an offender. Checks, one section each in the report:

``records_valid``      every record validates against the schema; state is
                       in ``states.yml``; ``state_reason`` is in the closed
                       vocabulary of its state
``cpes_valid``         every stored CPE (``record.cpe``, ``proposal.cpe``)
                       passes the ABNF validator; custom files load (the
                       loader itself rejects invalid entries)
``history_allowed``    every ``history.jsonl`` line is a transition allowed
                       by ``states.yml``; per input, the chain is contiguous
                       and ends at the record's current state
``candidate_evidence`` a CANDIDATE / VALIDATED / PUBLISHED record whose
                       ``agent-*`` or ``search-heuristic`` component lacks
                       verified evidence
``custom_duplicates``  duplicate ``cpeName`` across custom files, or a
                       custom entry that also exists in the official
                       snapshot without ``superseded_by`` (only when the
                       official snapshot is loaded)
``published_indexed``  a PUBLISHED record whose CPE the configured index
                       does not return; a VALIDATED record whose CPE is
                       already in a custom file (half-published: the
                       dictionary was written, the state was not)
``search_cache_valid`` (session 4a, §4.3/§6.3) an ``enrichment.l1``
                       with ``status: ok`` names a search cache file that
                       exists and holds a valid §6.3 record; a
                       ``search-heuristic`` component comes from such a run
``jobs_consistent``    (session 2, §4.9/§6.10) every job file validates
                       against ``job.schema.json``; stale ``running`` jobs
                       are swept (``failed: timeout``) and reported; every
                       ``record.enrichment.l2[].job`` names an existing job
                       of that record and component whose status matches
                       the entry (``done`` for an answer, ``failed`` /
                       ``cancelled`` for an error) and whose usage equals
                       the entry's usage

The official snapshot is opt-in (``--official``): loading 1.77M entries
takes a while; without it the report says so explicitly.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from cpegen.dictionary import LocalDictionary
from cpegen.validator import validate_formatted_string
from cpegen.wfn import WFN, bind_component

from .dictionaries import CustomDictionary, CustomDictionaryError, load_custom
from .enrich.l1 import L1_SOURCE
from .jobs import JobError, JobStore
from .records import RecordError, RecordStore, components_of
from .search.base import read_search_cache, search_record_errors
from .states import EVIDENCE_SOURCES, StateMachine, reason_base
from .tracker import TrackerError, read_history

EVIDENCE_STATES = ("CANDIDATE", "VALIDATED", "PUBLISHED")


@dataclass
class Check:
    name: str
    offenders: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.offenders


@dataclass
class IntegrityReport:
    checks: list[Check]
    records: int
    custom_entries: int
    official_loaded: bool

    @property
    def ok(self) -> bool:
        return all(c.ok for c in self.checks)

    def to_markdown(self) -> str:
        out = ["# cpe-ops integrity report", "",
               f"- records: {self.records}",
               f"- custom dictionary entries: {self.custom_entries}",
               f"- official snapshot: {'loaded' if self.official_loaded else 'not loaded (pass --official)'}",
               f"- result: **{'CLEAN' if self.ok else 'FAIL'}**", ""]
        for c in self.checks:
            out.append(f"## {c.name} — {'ok' if c.ok else f'{len(c.offenders)} offender(s)'}")
            out.append("")
            for note in c.notes:
                out.append(f"> {note}")
            if c.notes:
                out.append("")
            for o in c.offenders:
                out.append(f"- {o}")
            if c.offenders:
                out.append("")
        return "\n".join(out).rstrip() + "\n"


class Index:
    """What "the configured index" answers offline: custom files plus, when
    loaded, the official snapshot (``LocalDictionary``)."""

    def __init__(self, customs: Iterable[CustomDictionary], official: LocalDictionary | None = None):
        self.customs = list(customs)
        self.official = official
        self._custom_names: set[str] = set()
        for c in self.customs:
            self._custom_names |= c.cpe_names()

    def in_custom(self, cpe: str) -> bool:
        return cpe in self._custom_names

    def in_official(self, cpe: str) -> bool:
        if self.official is None:
            return False
        try:
            wfn = WFN.unbind(cpe)
        except ValueError:
            return False
        vendor, product = bind_component(wfn.vendor), bind_component(wfn.product)
        return any(e.cpe_name == cpe for e in self.official.entries_for_pair(vendor, product))

    def has_cpe(self, cpe: str) -> bool:
        return self.in_custom(cpe) or self.in_official(cpe)


def load_customs(paths: Iterable[Path], schema: dict[str, Any],
                 check: Check) -> list[CustomDictionary]:
    customs: list[CustomDictionary] = []
    for p in paths:
        if not Path(p).is_file():
            check.notes.append(f"custom dictionary not present: {p}")
            continue
        try:
            customs.append(load_custom(p, schema))
        except CustomDictionaryError as exc:
            check.offenders.append(str(exc))
    return customs


def check_jobs(store_records: dict[str, dict[str, Any]], jobs: JobStore | None,
               check: Check, *, sweep: bool = True) -> None:
    """The ``jobs_consistent`` check (see module doc)."""
    if jobs is None:
        check.notes.append("no job store configured: jobs not checked")
        return
    if sweep:
        swept = jobs.sweep_stale()
        if swept:
            check.notes.append(f"{len(swept)} stale running job(s) marked failed: timeout: " + ", ".join(swept))
    loaded: dict[str, Any] = {}
    for job_id in jobs.ids():
        try:
            job = jobs.load(job_id)
        except JobError as exc:
            check.offenders.append(f"job {job_id}: {exc}")
            continue
        errors = jobs.validate(job.data)
        for e in errors[:3]:
            check.offenders.append(f"job {job_id}: {e}")
        if job.status == "running" and not sweep:
            check.notes.append(f"job {job_id} is running (not swept)")
        loaded[job_id] = job
    if not loaded:
        check.notes.append("no jobs")
    for input_id, record in store_records.items():
        entries = ((record.get("enrichment") or {}).get("l2")) or []
        for n, entry in enumerate(entries):
            job_id = entry.get("job")
            if not job_id:
                check.notes.append(f"{input_id}: l2 entry #{n} has no job (pre-session-2 record)")
                continue
            job = loaded.get(job_id)
            if job is None:
                check.offenders.append(f"{input_id}: l2 entry #{n} names missing job {job_id}")
                continue
            if job.record != input_id or job.stage != "l2" or job.component != entry.get("component"):
                check.offenders.append(f"{input_id}: l2 entry #{n} job {job_id} is for "
                                       f"{job.record}/{job.stage}/{job.component}")
            expected = "done" if entry.get("error") is None or str(entry.get("error", "")).startswith("null:") \
                else ("failed", "cancelled")
            ok = job.status == expected if isinstance(expected, str) else job.status in expected
            if not ok:
                check.offenders.append(f"{input_id}: l2 entry #{n} job {job_id} is {job.status}, "
                                       f"entry says {'answer' if expected == 'done' else 'error'}")
            usage = entry.get("usage") or {}
            for key in ("in", "out", "reasoning"):
                if int(usage.get(key) or 0) != int(job.usage.get(key) or 0):
                    check.offenders.append(f"{input_id}: l2 entry #{n} usage.{key} "
                                           f"{usage.get(key)} != job {job_id} usage.{key} {job.usage.get(key)}")
                    break


def check_search_cache(records: dict[str, dict[str, Any]], check: Check,
                       data_root: Path | None) -> None:
    """``search_cache_valid`` (session 4a, §4.3/§6.3): an L1 run that says
    ``status: ok`` must name a cache file that exists and holds a valid
    §6.3 search record, and a ``search-heuristic`` component must come
    from such a run — a hint whose search cannot be re-read is a
    fabricated hint, exactly what §9 "unreadable source → write nothing"
    forbids."""
    if data_root is None:
        check.notes.append("data root unknown: cache paths not resolved")
    for input_id, record in sorted(records.items()):
        l1 = ((record.get("enrichment") or {}).get("l1")) or {}
        hinted = sorted(name for name, comp in components_of(record).items()
                        if str(comp.get("source") or "").startswith(L1_SOURCE))
        status = l1.get("status")
        if hinted and not l1:
            check.offenders.append(f"{input_id}: {', '.join(hinted)} from {L1_SOURCE} "
                                   f"without an enrichment.l1 entry")
            continue
        if hinted and status != "ok":
            check.offenders.append(f"{input_id}: {', '.join(hinted)} from {L1_SOURCE} "
                                   f"but enrichment.l1.status is {status!r}")
        if status != "ok":
            continue
        cache = l1.get("cache")
        if not cache:
            if hinted:
                check.offenders.append(f"{input_id}: enrichment.l1 ok with hints but no cache path")
            continue
        if data_root is None:
            continue
        path = Path(cache)
        if not path.is_absolute():
            path = data_root / path
        if not path.is_file():
            check.offenders.append(f"{input_id}: search cache {cache} not found")
            continue
        if read_search_cache(path) is None:
            errors = search_record_errors(_read_json(path))
            check.offenders.append(f"{input_id}: search cache {cache}: "
                                   f"{'; '.join(errors[:3]) or 'unreadable'}")


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
        return f"unreadable: {exc.__class__.__name__}"


ALTERNATIVE_RELATIONS = ("component_identity", "host_platform", "vendor_variant", "renamed", "other")


def check_alternatives(records: dict[str, Any], check: "Check") -> None:
    """``alternatives_valid`` (contract 9): an offender is an
    ``alternatives[]`` entry whose ``cpe`` fails the validator, whose
    ``relation`` is outside the vocabulary, that duplicates the record's
    own (part, vendor, product, version), or a list longer than 5."""
    for input_id, record in sorted(records.items()):
        alts = record.get("alternatives") or []
        if len(alts) > 5:
            check.offenders.append(f"{input_id}: alternatives has {len(alts)} entries (max 5)")
        own = tuple((record.get(n) or {}).get("value") for n in ("part", "vendor", "product", "version"))
        for n, alt in enumerate(alts):
            cpe = alt.get("cpe")
            if not isinstance(cpe, str) or not validate_formatted_string(cpe).ok:
                check.offenders.append(f"{input_id}: alternatives[{n}].cpe {cpe!r} fails the validator")
            relation = alt.get("relation")
            if relation not in ALTERNATIVE_RELATIONS:
                check.offenders.append(f"{input_id}: alternatives[{n}].relation {relation!r} outside {ALTERNATIVE_RELATIONS}")
            alt_triple = (alt.get("part"), alt.get("vendor"), alt.get("product"), alt.get("version"))
            if alt_triple == own and all(v is not None for v in own):
                check.offenders.append(f"{input_id}: alternatives[{n}] duplicates the record's own (part, vendor, product, version)")


def check_proposal_consistent(records: dict[str, Any], check: "Check") -> None:
    """``proposal_consistent`` (contract 9): ``proposal`` non-null with
    ``proposal.cpe != record.cpe``, or ``proposal.case`` outside
    ``{A,B,C}``; a CANDIDATE record with no ``proposal``, no ``rubric``,
    or ``rubric.gates.candidate_ok`` false."""
    for input_id, record in sorted(records.items()):
        proposal = record.get("proposal")
        if proposal is not None:
            if proposal.get("case") not in ("A", "B", "C"):
                check.offenders.append(f"{input_id}: proposal.case {proposal.get('case')!r} outside {{A,B,C}}")
            if record.get("cpe") is not None and proposal.get("cpe") != record.get("cpe"):
                check.offenders.append(f"{input_id}: proposal.cpe {proposal.get('cpe')!r} != record.cpe {record.get('cpe')!r}")
        if record.get("state") == "CANDIDATE":
            if proposal is None:
                check.offenders.append(f"{input_id}: CANDIDATE without a proposal")
            rubric = record.get("rubric")
            if rubric is None:
                check.offenders.append(f"{input_id}: CANDIDATE without a rubric")
            elif not (rubric.get("gates") or {}).get("candidate_ok"):
                check.offenders.append(f"{input_id}: CANDIDATE but rubric.gates.candidate_ok is false")


def check_ingest_provenance(records: dict[str, Any], customs: "Iterable[CustomDictionary]",
                            aliases_titles: "Iterable[dict[str, Any]]", check: "Check") -> None:
    """``ingest_provenance`` (contract 9): a custom entry whose
    ``record`` field names a record that is not PUBLISHED, or whose
    ``cpeName`` differs from that record's ``cpe``. ``aliases.yml``
    entries whose ``record`` field names a non-PUBLISHED record fold into
    this check too."""
    for cd in customs:
        for e in cd.entries:
            rid = e.get("record")
            if rid is None:
                continue
            record = records.get(rid)
            if record is None:
                check.offenders.append(f"{cd.path}: entry {e.get('cpeName')} names missing record {rid}")
                continue
            if record.get("state") != "PUBLISHED":
                check.offenders.append(f"{cd.path}: entry {e.get('cpeName')} names record {rid} which is "
                                       f"{record.get('state')}, not PUBLISHED")
            else:
                record_cpe = record.get("cpe") or (record.get("proposal") or {}).get("cpe")
                if record_cpe != e.get("cpeName"):
                    check.offenders.append(f"{cd.path}: entry cpeName {e.get('cpeName')} != record {rid}.cpe "
                                           f"{record_cpe!r}")
    for entry in aliases_titles:
        rid = entry.get("record")
        if not rid:
            continue
        record = records.get(rid)
        if record is None:
            check.offenders.append(f"aliases.yml: alias {entry.get('alias')!r} names missing record {rid}")
        elif record.get("state") != "PUBLISHED":
            check.offenders.append(f"aliases.yml: alias {entry.get('alias')!r} names record {rid} which is "
                                   f"{record.get('state')}, not PUBLISHED")


def check_component_values_raw(records: dict[str, Any], check: "Check") -> None:
    """``component_values_raw`` (contract 9, F-15): any component
    ``value`` containing a backslash -- component values are stored raw;
    ``wfn.bind_component`` adds the escapes, so a backslash in a stored
    value is a double-escape."""
    from .config import ALL_COMPONENTS
    for input_id, record in sorted(records.items()):
        for name in ALL_COMPONENTS:
            value = (record.get(name) or {}).get("value")
            if isinstance(value, str) and "\\" in value:
                check.offenders.append(f"{input_id}: {name} value {value!r} contains a backslash (double-escaped, F-15)")
        for n, alt in enumerate(record.get("alternatives") or []):
            for name in ("vendor", "product", "version"):
                value = alt.get(name)
                if isinstance(value, str) and "\\" in value:
                    check.offenders.append(f"{input_id}: alternatives[{n}].{name} value {value!r} contains a backslash")


def load_aliases_titles(paths_data_root: "Path | None", aliases_path: "Path | None") -> list[dict[str, Any]]:
    """``data/aliases.yml`` titles entries, or ``[]`` when the file is
    absent (it does not exist until the first ``cpeops ingest``, contract
    7.8)."""
    if aliases_path is None or not aliases_path.is_file():
        return []
    from . import yamlish
    try:
        data = yamlish.load(aliases_path)
    except Exception:
        return []
    if not isinstance(data, dict):
        return []
    return [e for e in (data.get("titles") or []) if isinstance(e, dict)]


def run(store: RecordStore, machine: StateMachine, history_path: Path,
        custom_paths: Iterable[Path], custom_schema: dict[str, Any],
        official: LocalDictionary | None = None, *, jobs: JobStore | None = None,
        sweep_jobs: bool = True, data_root: Path | None = None) -> IntegrityReport:
    c_records = Check("records_valid")
    c_cpes = Check("cpes_valid")
    c_history = Check("history_allowed")
    c_evidence = Check("candidate_evidence")
    c_dups = Check("custom_duplicates")
    c_index = Check("published_indexed")
    c_jobs = Check("jobs_consistent")
    c_search = Check("search_cache_valid")
    c_alternatives = Check("alternatives_valid")
    c_proposal = Check("proposal_consistent")
    c_ingest_prov = Check("ingest_provenance")
    c_raw = Check("component_values_raw")

    # records ------------------------------------------------------------
    records: dict[str, dict[str, Any]] = {}
    for input_id in store.ids():
        try:
            record = store.load(input_id)
        except RecordError as exc:
            c_records.offenders.append(f"{input_id}: {exc}")
            continue
        records[input_id] = record
        errors = store.validate(record)
        for e in errors[:3]:
            c_records.offenders.append(f"{input_id}: {e}")
        state = record.get("state")
        if not machine.is_state(state):
            c_records.offenders.append(f"{input_id}: state {state!r} not in states.yml")
        reason = record.get("state_reason")
        vocab = machine.resting_reason_vocabulary(state) if state else None
        if reason and vocab is not None and reason_base(reason) not in vocab:
            c_records.offenders.append(f"{input_id}: state_reason {reason!r} not in {state} vocabulary")
        for label, cpe in (("cpe", record.get("cpe")),
                           ("proposal.cpe", (record.get("proposal") or {}).get("cpe"))):
            if cpe and not validate_formatted_string(cpe).ok:
                c_cpes.offenders.append(f"{input_id}: {label} {cpe} fails the validator")
        if state in EVIDENCE_STATES:
            for name, comp in components_of(record).items():
                source = comp.get("source") or ""
                if source.startswith(EVIDENCE_SOURCES):
                    evidence = comp.get("evidence") or []
                    if not any(isinstance(e, dict) and e.get("verified") is True for e in evidence):
                        c_evidence.offenders.append(f"{input_id}: {name} ({source}) without verified evidence")

    # history ------------------------------------------------------------
    try:
        history = read_history(history_path)
    except TrackerError as exc:
        history = []
        c_history.offenders.append(str(exc))
    chains: dict[str, list[dict[str, Any]]] = {}
    for n, h in enumerate(history, 1):
        frm, to, actor = h.get("from"), h.get("to"), h.get("actor")
        if not machine.allowed(frm, to, actor):
            c_history.offenders.append(f"history line {n}: {frm} -> {to} by {actor} not allowed")
        chains.setdefault(str(h.get("input_id")), []).append(h)
    for input_id, lines in chains.items():
        for prev, cur in zip(lines, lines[1:]):
            if prev.get("to") != cur.get("from"):
                c_history.offenders.append(
                    f"{input_id}: chain break {prev.get('to')} then from {cur.get('from')}")
        record = records.get(input_id)
        if record is None:
            c_history.offenders.append(f"{input_id}: history without a record")
        elif lines[-1].get("to") != record.get("state"):
            c_history.offenders.append(
                f"{input_id}: last transition ends at {lines[-1].get('to')}, record says {record.get('state')}")

    # custom dictionaries -------------------------------------------------
    customs = load_customs(custom_paths, custom_schema, c_cpes)
    index = Index(customs, official)
    seen: dict[str, str] = {}
    for cd in customs:
        for e in cd.entries:
            name = e["cpeName"]
            if name in seen:
                c_dups.offenders.append(f"{name}: in {seen[name]} and {cd.path}")
            seen[name] = str(cd.path)
            if official is not None and not e.get("superseded_by") and index.in_official(name):
                c_dups.offenders.append(f"{name}: exists in the official snapshot; set superseded_by ({cd.path})")
    if official is None:
        c_dups.notes.append("official snapshot not loaded: duplicates against NVD not checked")
        c_index.notes.append("official snapshot not loaded: index = custom files only")

    # published / validated vs index ----------------------------------------
    for input_id, record in records.items():
        state = record.get("state")
        cpe = (record.get("proposal") or {}).get("cpe") or record.get("cpe")
        if state == "PUBLISHED":
            if not cpe:
                c_index.offenders.append(f"{input_id}: PUBLISHED without a CPE")
            elif not index.has_cpe(cpe):
                c_index.offenders.append(f"{input_id}: PUBLISHED but {cpe} not found by the index")
        elif state == "VALIDATED" and cpe and index.in_custom(cpe):
            c_index.offenders.append(f"{input_id}: VALIDATED but {cpe} already in a custom file (half-published)")

    # jobs ---------------------------------------------------------------
    check_jobs(records, jobs, c_jobs, sweep=sweep_jobs)

    # L1 search caches (session 4a) -----------------------------------------
    check_search_cache(records, c_search, data_root)

    # F10.6 (session 6b, contract section 9) -----------------------------
    check_alternatives(records, c_alternatives)
    check_proposal_consistent(records, c_proposal)
    aliases_path = (data_root / "data" / "aliases.yml") if data_root is not None else None
    aliases_titles = load_aliases_titles(data_root, aliases_path)
    check_ingest_provenance(records, customs, aliases_titles, c_ingest_prov)
    check_component_values_raw(records, c_raw)

    checks = [c_records, c_cpes, c_history, c_evidence, c_dups, c_index, c_jobs, c_search,
             c_alternatives, c_proposal, c_ingest_prov, c_raw]
    return IntegrityReport(checks, len(records), sum(len(c.entries) for c in customs),
                           official is not None)
