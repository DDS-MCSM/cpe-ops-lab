"""``cpeops web`` — the verdict server: v1 component-verdict queue over a
gold CSV (ARCHITECTURE.md §11.14.5, contract §6), v2 candidate review
(CANDIDATE -> VALIDATED/REJECTED, F10.6 contract §10), and, since F10.7
(§4.9, S-7), the **Today / operating view**: ``/api/today`` (candidates,
resolved-for-free, in-pipeline, workers, usage), ``/api/jobs`` (list the
ledger; launch a batch stage on one record or a selection as a background
subprocess — the same ``cpeops batch`` a session runs by hand), and
``/api/config`` (what is wired: key *presence* only, never a secret value).

Standalone ``http.server`` handler, **not** a ``cpegen.review_web._Handler``
subclass (§10.1): the two queues share no row/CSV semantics with the review
portal, and a second handler over the same records would mean two write
paths. What §2.2 wanted — reuse, not inheritance — comes from *importing*
``review_web.bind_components`` (via :mod:`cpeops.verdict`), not subclassing.
``review_ui.html`` stays untouched.

Same conventions throughout (127.0.0.1 only, ``--identity`` required, UTC
timestamps, JSON API, one self-contained HTML file per page); every write
goes through :mod:`cpeops.verdict` or a spawned ``cpeops batch`` — never a
raw record write from this module. ``/api/verdict`` itself never touches a
record except through ``Tracker.transition`` — the same guards as
``tracker --set-state``.

The **component queue** (``--queue``) is defined by the gold CSV: rows whose
``verdict`` is not final (``annotated`` / ``not_software``), keyed
``input_id_for(title)``, minus records already carrying ``record.assisted``
and minus records in ``NOT_APPLICABLE`` — the blind slice excludes itself
via its own final verdicts and is never re-annotated. A row without a
matching record is listed (``has_record: false``) but is not actionable.

The **candidates queue** (``--candidates``) is every record in state
CANDIDATE across the whole store, ordered by lowest rubric block score
then by ``updated_at`` (§10.2: the shakiest proposals surface first).
``--queue`` and ``--candidates`` may both be on at once; the UI shows two
tabs sharing one ``/api/record/<id>`` and one ``/api/verdict``. Neither is
required to start the server any more (F10.7): the Today view stands on
its own, reading records and jobs directly.

**Enrich** (``POST /api/jobs``) does not call a provider in this process:
it queues a launch through :class:`cpeops.launcher.Launcher` (F-26, S-10b
contract §2), which spawns ``python -m cpeops batch --records <ids>
--stage <stage> --identity <identity>`` as a background subprocess (the
exact command a session would type) once fewer than
``policy.launch.max_concurrent`` are already running, and returns
immediately — the job(s) it creates appear in ``GET /api/jobs`` (and in
Workers on the next ``/api/today`` poll) once the subprocess reaches them.
No job id is guessed or reserved here: jobs are ``JobStore``'s alone to
create (AGENTS.md §2). ``GET /api/jobs/launches`` and
``GET /api/jobs/launches/<id>/log`` (F-24 complete, S-10b contract §3)
show every launch's state — including a failed or empty one — without a
terminal.
"""

from __future__ import annotations

import json
import os
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from cpegen.dictionary.index import _dict_key
from cpegen.wfn import split_formatted_string

from . import yamlish
from .config import ALL_COMPONENTS, ConfigError, Paths, Settings, Thresholds, is_env_name, load_settings
from .export import BLIND_FINAL_VERDICTS, read_queue_csv
from .jobs import JobStore, parse_since, tokens_of
from .launcher import BATCH_STAGES, DEFAULT_LOG_TAIL, Launcher, LauncherError
from .records import RecordError, RecordStore, input_id_for
from .resolve import Index, IndexLoader, ResolveError
from .tracker import Tracker, TransitionRefused
from .verdict import (EDITABLE, VerdictError, apply_confirm, apply_edit, apply_not_software,
                      apply_reject, apply_reopen, apply_validate)

UI_ASSET = Path(__file__).with_name("verdict_ui.html")
TODAY_UI_ASSET = Path(__file__).with_name("today_ui.html")
RECORD_ID_RE = re.compile(r"^/api/record/([0-9a-f]{16})$")
LAUNCH_LOG_RE = re.compile(r"^/api/jobs/launches/([0-9A-Za-z_-]+)/log$")
RUBRIC_BLOCKS = ("A", "B", "C", "D", "E", "F", "G")
PIPELINE_STATES = ("PENDING", "UNRESOLVED", "UNVERIFIED")


class WebError(ValueError):
    """The server cannot be started as asked; nothing was started."""


def _min_rubric_score(record: dict[str, Any]) -> int:
    """The lowest of the seven rubric block scores — 0 when there is no
    rubric at all (should not happen for a CANDIDATE record; treated as
    "surface first" rather than crash if it ever does, §9 catches it)."""
    rubric = record.get("rubric") or {}
    scores = [b.get("score") for name in RUBRIC_BLOCKS if isinstance(b := rubric.get(name), dict)
              and isinstance(b.get("score"), int)]
    return min(scores) if scores else 0


def record_view(store: RecordStore, input_id: str) -> dict[str, Any] | None:
    """Everything the UI needs to render one record, for either queue:
    the eleven components (§10.2 — ``editable`` now covers all of
    :data:`cpeops.verdict.EDITABLE`), the generated proposal and rubric
    (F10.6, when present), the existing alternatives (D-20), the top-5
    ``candidates[]``, and the current verdict stamp."""
    try:
        record = store.load(input_id)
    except RecordError:
        return None
    components: dict[str, Any] = {}
    for name in ALL_COMPONENTS:
        comp = record.get(name) or {}
        components[name] = {"value": comp.get("value"), "source": comp.get("source"),
                            "confidence": comp.get("confidence"), "note": comp.get("note"),
                            "editable": name in EDITABLE,
                            "evidence": comp.get("evidence") or [],
                            "history": comp.get("history") or []}
    return {"input_id": record["input_id"], "input": record["input"], "origin": record.get("origin"),
            "state": record["state"], "state_reason": record.get("state_reason"),
            "components": components, "candidates": record.get("candidates") or [],
            "cpe": record.get("cpe"), "match": record.get("match"),
            "proposal": record.get("proposal"), "rubric": record.get("rubric"),
            "alternatives": record.get("alternatives") or [],
            "assisted": record.get("assisted")}


def apply_verdict(store: RecordStore, tracker: Tracker, identity: str,
                  payload: dict[str, Any]) -> dict[str, Any]:
    """The single write path for both queues (§10.2): ``confirm`` /
    ``edit`` / ``not_software`` (v1, component verdicts) and ``validate`` /
    ``reject`` / ``reopen`` (v2, generated-proposal verdicts and F-13)."""
    input_id = str(payload.get("input_id") or "").strip()
    action = str(payload.get("action") or "").strip()
    if not input_id:
        raise VerdictError("input_id is required")
    try:
        record = store.load(input_id)
    except RecordError as exc:
        raise VerdictError(str(exc))
    if action == "confirm":
        note, refs = _note_refs(payload)
        apply_confirm(tracker, record, identity=identity, note=note, refs=refs)
    elif action == "edit":
        note, refs = _note_refs(payload)
        edits = payload.get("edits") or {}
        alternatives = payload.get("alternatives")
        if not isinstance(edits, dict):
            raise VerdictError("edits must be an object")
        if not edits and not alternatives:
            raise VerdictError("edit needs a non-empty 'edits' object or 'alternatives'")
        reopen = bool(payload.get("reopen"))
        apply_edit(tracker, record, {str(k): v for k, v in edits.items()}, identity=identity,
                  note=note, refs=refs, alternatives=alternatives, reopen=reopen)
    elif action == "not_software":
        note, refs = _note_refs(payload)
        reason = str(payload.get("reason") or "").strip()
        if not reason:
            raise VerdictError("not_software needs a 'reason'")
        apply_not_software(tracker, record, reason, identity=identity, note=note, refs=refs)
    elif action == "validate":
        apply_validate(tracker, record, identity=identity)
    elif action == "reject":
        reason = str(payload.get("reason") or "").strip()
        if not reason:
            raise VerdictError("reject needs a 'reason'")
        apply_reject(tracker, record, reason, identity=identity)
    elif action == "reopen":
        reason = str(payload.get("reason") or "reopen_manual").strip()
        apply_reopen(tracker, record, identity=identity, reason=reason)
    else:
        raise VerdictError(f"unknown action {action!r} "
                           "(confirm | edit | not_software | validate | reject | reopen)")
    return {"input_id": record["input_id"], "state": record["state"], "assisted": record.get("assisted")}


def _note_refs(payload: dict[str, Any]) -> tuple[Any, Any]:
    refs = payload.get("refs")
    if refs is not None and not isinstance(refs, (list, str)):
        raise VerdictError("refs must be a list of URLs or a newline-separated string")
    return payload.get("note"), refs


# ------------------------------------------------------------- v1: component queue


@dataclass
class QueueState:
    queue_path: Path
    identity: str
    store: RecordStore
    tracker: Tracker
    rows: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def load(cls, queue_path: Path | str, identity: str, store: RecordStore,
            tracker: Tracker) -> "QueueState":
        try:
            rows = read_queue_csv(queue_path)
        except Exception as exc:  # ExportError, OSError
            raise WebError(f"web: {exc}")
        state = cls(Path(queue_path), identity, store, tracker, rows)
        snapshot = state.queue_snapshot()
        if not any(e["has_record"] for e in snapshot["pending"]):
            raise WebError(
                f"web: {queue_path}: zero pending rows map to an existing record "
                f"(run `cpeops batch --input {queue_path} --origin <name> --stage l0` first)")
        return state

    def _record_for(self, title: str) -> dict[str, Any] | None:
        try:
            return self.store.load(input_id_for(title))
        except RecordError:
            return None

    def queue_snapshot(self) -> dict[str, Any]:
        blind_closed = 0
        pending: list[dict[str, Any]] = []
        done = 0
        for index, row in enumerate(self.rows):
            verdict = (row.get("verdict") or "").strip()
            if verdict in BLIND_FINAL_VERDICTS:
                blind_closed += 1
                continue
            title = (row.get("title") or "").strip()
            if not title:
                continue
            input_id = input_id_for(title)
            record = self._record_for(title)
            has_record = record is not None
            if has_record and (record.get("assisted") or record.get("state") == "NOT_APPLICABLE"):
                done += 1
                continue
            pending.append({"index": index, "input_id": input_id, "title": title,
                            "state": record.get("state") if record else None,
                            "has_record": has_record})
        return {"identity": self.identity, "total": len(self.rows), "blind_closed": blind_closed,
                "pending": pending, "done": done}


# ------------------------------------------------------------- v2: candidates queue


@dataclass
class CandidatesState:
    store: RecordStore
    tracker: Tracker
    identity: str

    def candidates_snapshot(self) -> dict[str, Any]:
        records = [r for r in self.store.iter_records() if r.get("state") == "CANDIDATE"]
        records.sort(key=lambda r: (_min_rubric_score(r), r.get("updated_at") or ""))
        items = [{"input_id": r["input_id"], "input": r["input"],
                  "case": (r.get("proposal") or {}).get("case"),
                  "cpe": (r.get("proposal") or {}).get("cpe"),
                  "vendor_variant_blocked": (r.get("proposal") or {}).get("vendor_variant_blocked"),
                  "min_rubric_score": _min_rubric_score(r), "updated_at": r.get("updated_at")}
                 for r in records]
        return {"identity": self.identity, "total": len(items), "items": items}


# ------------------------------------------------------ F10.7: Today / operating view (§4.9)


def _tokens_for(job_store: JobStore, input_id: str) -> int:
    return sum(tokens_of(j.usage) for j in job_store.for_record(input_id))


RESOLVED_TAB_STATES = ("RESOLVED", "VALIDATED", "PUBLISHED")


def resolved_for_free_items(store: RecordStore, job_store: JobStore) -> list[dict[str, Any]]:
    """RESOLVED / VALIDATED / PUBLISHED records, each with its **computed**
    token cost (§4.9: "the '0 tokens' badge is computed, not asserted") —
    I-2 guarantees every RESOLVED component is dictionary-backed, but a
    record can still have burned tokens earlier in its history (an L2
    proposal L0 later accepted or superseded, or a generated case B/C
    proposal that a human validated) and the badge must show that, not
    assume zero.

    F-37 (S-12/F11.3): also carries ``cpe``, the match ``rule`` (M1/M1A/…)
    and ``dictionary_source`` — what actually resolved it, not just that it
    did — so an operator can see the match at a glance instead of opening
    the record.

    F-46 (S-12/F11.3): VALIDATED and PUBLISHED used to vanish from every
    Today tab the moment a human validated a generated candidate or
    ``ingest`` published it -- the demo's own closing record disappeared
    from the screen. Both are included here with ``state`` (so the UI can
    badge them, never claiming RESOLVED for a state the record is not in)
    and ``dictionary`` — the match's dictionary_source for RESOLVED, or
    ``custom:<origin>`` once ``ingest`` has actually published it (a
    VALIDATED record has no dictionary entry yet, so ``dictionary`` is
    null there)."""
    out = []
    for r in store.iter_records():
        state = r.get("state")
        if state not in RESOLVED_TAB_STATES:
            continue
        match = r.get("match") or {}
        dictionary = match.get("dictionary_source") if state == "RESOLVED" \
            else (f"custom:{r.get('origin')}" if state == "PUBLISHED" else None)
        out.append({"input_id": r["input_id"], "input": r["input"], "origin": r.get("origin"),
                    "state": state,
                    "tokens": _tokens_for(job_store, r["input_id"]), "updated_at": r.get("updated_at"),
                    "cpe": r.get("cpe"), "rule": match.get("rule"),
                    "dictionary_source": dictionary})
    out.sort(key=lambda x: x["updated_at"] or "", reverse=True)
    return out


def _active_launch_tags(launcher: "Launcher | None") -> dict[str, str]:
    """``input_id -> "queued"|"running"`` for every record touched by a
    launch that has not settled yet (F-35, S-12/F11.3): Enrich on such a
    record would just queue a second launch racing the first."""
    tags: dict[str, str] = {}
    if launcher is None:
        return tags
    for entry in launcher.launches():
        state = entry.get("state")
        if state not in ("queued", "running"):
            continue
        for rid in entry.get("record_ids") or []:
            tags.setdefault(rid, state)
    return tags


def ready_for_generate(record: dict[str, Any]) -> bool:
    """F-41 (S-12/F11.3): a PENDING record whose vendor or product was just
    fixed by a human (F-41's reopen flow: Save edit fixes the pair, then
    reopens UNRESOLVED/UNVERIFIED -> PENDING) is exactly the shape
    ``cpeops generate`` needs for a case-A candidate — worth flagging in
    Today so the operator does not have to remember to run it."""
    if record.get("state") != "PENDING":
        return False
    return any(str((record.get(name) or {}).get("source") or "").startswith("human:")
              for name in ("vendor", "product"))


def in_pipeline_items(store: RecordStore, launcher: "Launcher | None" = None) -> list[dict[str, Any]]:
    """PENDING / UNRESOLVED / UNVERIFIED records — what Enrich can act on.

    F-35 (S-12/F11.3): each item carries a ``tag`` — ``"queued"``/``"running"``
    when a live launch already covers it, ``"review"`` for an UNRESOLVED
    ``ambiguous`` record (F-34's "nothing askable": the dictionary already
    proposed everything, only a human verdict is missing), ``"ready"`` for
    :func:`ready_for_generate` (F-41) — and ``enrich_disabled`` so the UI
    can grey out Enrich instead of letting an operator launch a batch that
    can only re-discover the same no-op."""
    active = _active_launch_tags(launcher)
    out = []
    for r in store.iter_records():
        if r.get("state") not in PIPELINE_STATES:
            continue
        rid = r["input_id"]
        tag = active.get(rid)
        if tag is None and r.get("state") == "UNRESOLVED" and r.get("state_reason") == "ambiguous":
            tag = "review"
        if tag is None and ready_for_generate(r):
            tag = "ready"
        out.append({"input_id": rid, "input": r["input"], "origin": r.get("origin"),
                    "state": r["state"], "state_reason": r.get("state_reason"),
                    "updated_at": r.get("updated_at"), "tag": tag, "enrich_disabled": tag is not None})
    out.sort(key=lambda x: x["updated_at"] or "")
    return out


def workers_items(job_store: JobStore) -> list[dict[str, Any]]:
    """Jobs currently ``running`` — the "who is working" panel."""
    return [{"job_id": j.id, "record": j.record, "origin": j.data.get("origin"), "stage": j.stage,
            "component": j.component, "last_step": j.last_step, "started_at": j.data.get("started_at"),
            "usage": j.usage}
           for j in job_store.iter_jobs(skip_unreadable=True) if j.status == "running"]


def today_snapshot(store: RecordStore, tracker: Tracker, job_store: JobStore, settings: Settings,
                   identity: str, launcher: "Launcher | None" = None) -> dict[str, Any]:
    """Everything ``today_ui.html`` renders in one call (§4.9): the three
    questions (waiting for me / resolved for free / still in the pipeline),
    who is working, and what has been spent — one poll, no separate
    counter file (jobs are the ledger, ARCHITECTURE.md §4.9). ``launcher``
    is optional (F-35, S-12/F11.3): without it, pipeline items just never
    carry a queued/running tag — same "server started without it" shape as
    ``jobs``/``paths``/``settings`` elsewhere in this module."""
    candidates = CandidatesState(store, tracker, identity).candidates_snapshot()
    resolved = resolved_for_free_items(store, job_store)
    pipeline = in_pipeline_items(store, launcher)
    workers = workers_items(job_store)
    policy = settings.policy
    usage_24h = job_store.usage(since=parse_since("24h"), skip_unreadable=True)
    usage_7d = job_store.usage(since=parse_since("7d"), by="origin", skip_unreadable=True)
    return {
        "identity": identity,
        "candidates": candidates,
        "resolved_for_free": {"total": len(resolved), "items": resolved},
        "in_pipeline": {"total": len(pipeline), "items": pipeline},
        "workers": workers,
        "usage": {"24h": usage_24h, "7d": usage_7d},
        "policy": {"auto_enrich": policy.auto_enrich,
                  "estimate_l2_tokens_per_call": policy.estimate_l2_tokens_per_call,
                  "budget": {"tokens_per_run": policy.budget.tokens_per_run,
                             "tokens_per_record": policy.budget.tokens_per_record,
                             "l2_calls_per_record": policy.budget.l2_calls_per_record}},
    }


def _record_title_and_result(store: "RecordStore | None", input_id: str,
                             component: "str | None") -> "tuple[str | None, str | None, str | None]":
    """(title, result, rule) for one Recent-jobs row (UX, S-12/F11.3) —
    reporting only, no engine change: ``result`` reads the record's
    *current* value for the job's component, not a value the job itself
    persisted (nothing stores that per-job), so it can differ from what
    this specific job wrote if a later job touched the same component.
    Honest label over a precise one: ``None`` when there is nothing to
    show, never a guess. ``rule`` is the record's current match rule
    (M1/M1A/…) — only meaningful, and only returned, for a job with no
    single component (L0 / resolve-again): the UI shows it in place of a
    component result, formatted the same way as the Resolved tab (F-37)."""
    if store is None:
        return None, None, None
    try:
        record = store.load(input_id)
    except RecordError:
        return None, None, None
    title = record.get("input")
    result = None
    rule = None
    if component:
        value = (record.get(component) or {}).get("value")
        if value:
            result = f"{component} → {value}"
    else:
        rule = (record.get("match") or {}).get("rule")
    return title, result, rule


def jobs_list(job_store: JobStore, store: "RecordStore | None" = None, *,
             record: "str | None" = None, limit: int = 100) -> list[dict[str, Any]]:
    jobs = list(job_store.iter_jobs(skip_unreadable=True))
    if record:
        jobs = [j for j in jobs if j.record == record]
    jobs.sort(key=lambda j: j.data["updated_at"], reverse=True)
    jobs = jobs[:limit]
    out = []
    for j in jobs:
        title, result, rule = _record_title_and_result(store, j.record, j.component)
        out.append({"job_id": j.id, "status": j.status, "record": j.record, "origin": j.data.get("origin"),
                    "stage": j.stage, "component": j.component, "last_step": j.last_step,
                    "usage": j.usage, "error": j.error, "updated_at": j.data["updated_at"],
                    "title": title, "result": result, "rule": rule})
    return out


# Spawning `cpeops batch` subprocesses is `launcher.Launcher`'s job alone
# (F-26, S-10b contract §2): a FIFO queue with `policy.launch.max_concurrent`,
# instead of one `subprocess.Popen` per `POST /api/jobs`. See `handle_jobs_launch`.


def _key_present(env_name: "str | None") -> "bool | None":
    """Presence only, never the value (§4.9 Config page)."""
    import os
    if not env_name:
        return None
    if not is_env_name(env_name):       # a key pasted where a name belongs: not a name, so no key
        return False
    return env_name in os.environ and bool(os.environ[env_name])


def config_snapshot(paths: Paths, settings: Settings, thresholds: Thresholds) -> dict[str, Any]:
    """``GET /api/config`` (§4.9): what is wired, key *presence* only —
    never a provider base URL's credentials nor an env var's value."""
    providers = {}
    # Places where ``api_key_env`` holds something that is not a variable
    # name (most likely the key itself). The value is never returned.
    secrets: list[str] = []

    def env_name(where: str, value: Any) -> "str | None":
        if value is None or value == "":
            return None
        if is_env_name(value):
            return value
        secrets.append(where)
        return None

    for name, raw in settings.section("providers").items():
        if not isinstance(raw, dict):
            continue
        shown = env_name(f"providers.{name}.api_key_env", raw.get("api_key_env"))
        providers[name] = {"type": raw.get("type"), "base_url": raw.get("base_url"),
                           "api_key_env": shown,
                           "secret_in_config": bool(raw.get("api_key_env")) and shown is None,
                           "key_present": _key_present(raw.get("api_key_env"))}
    tasks = {}
    for name, raw in settings.section("tasks").items():
        if isinstance(raw, dict):
            tasks[name] = {"provider": raw.get("provider"), "model": raw.get("model")}
    search = settings.search
    fetch = settings.fetch
    index = settings.section("index")
    official = settings.section("sources").get("official") or {}
    snapshot_path = settings.official_snapshot(paths)
    env_name("search.api_key_env", search.api_key_env)
    env_name("sources.official.api_key_env", official.get("api_key_env"))
    custom = []
    for path in settings.custom_dictionaries(paths):
        custom.append({"path": str(path), "exists": path.is_file(),
                       "origin": path.stem})
    return {
        "providers": providers,
        "tasks": tasks,
        "search": {"provider": search.provider, "key_present": (None if search.provider in ("session", "none")
                                  else _key_present(search.api_key_env)),
                  "cache_dir": search.cache_dir, "ttl_days": search.ttl_days},
        "fetch": {"cache_dir": fetch.cache_dir, "max_urls": fetch.max_urls},
        "index": {"backend": index.get("backend") or "local",
                 "official_snapshot": str(snapshot_path) if snapshot_path else None,
                 "official_snapshot_present": bool(snapshot_path and snapshot_path.is_file()),
                 "custom": custom},
        "sources": {"official": {"api": official.get("api"),
                                 "key_present": _key_present(official.get("api_key_env")),
                                 "refresh_days": official.get("refresh_days")}},
        "thresholds": {"calibrated": thresholds.calibrated,
                      "calibration_archive": thresholds.raw.get("calibration_archive"),
                      "target_precision": (thresholds.raw.get("targets") or {}).get("precision")},
        "is_example_providers": settings.is_example,
        "secrets_in_config": secrets,
    }


@dataclass
class WebState:
    store: RecordStore
    tracker: Tracker
    identity: str
    queue: "QueueState | None" = None
    candidates: "CandidatesState | None" = None
    # F10.7 (§4.9): optional so existing verdict-only construction (tests,
    # embedders) keeps working; cmd_web always supplies them. handle_today /
    # handle_jobs_* / handle_config refuse cleanly (ok: false) when absent,
    # the same shape as handle_queue/handle_candidates when --queue/--candidates
    # are not configured.
    jobs: "JobStore | None" = None
    paths: "Paths | None" = None
    settings: "Settings | None" = None
    thresholds: "Thresholds | None" = None
    # F-26/D-25 (S-10b contract §2): the FIFO launch queue. Optional for the
    # same reason as jobs/paths/settings — cmd_web always supplies it.
    launcher: "Launcher | None" = None
    # F-39 (S-12/F11.3): the dictionary, for GET /api/pair. Same optionality
    # reason as jobs/paths/settings/launcher.
    index_loader: "IndexLoader | None" = None


def handle_queue(state: WebState) -> dict[str, Any]:
    if state.queue is None:
        return {"ok": False, "error": "no --queue configured for this server"}
    return {"ok": True, **state.queue.queue_snapshot()}


def handle_candidates(state: WebState) -> dict[str, Any]:
    if state.candidates is None:
        return {"ok": False, "error": "no --candidates configured for this server"}
    return {"ok": True, **state.candidates.candidates_snapshot()}


def handle_record(state: WebState, input_id: str) -> dict[str, Any]:
    view = record_view(state.store, input_id)
    if view is None:
        return {"ok": False, "error": f"no record {input_id}"}
    return {"ok": True, **view}


PAIR_CAP = 200


def pair_entries(index: Index, vendor: str, product: str, *, cap: int = PAIR_CAP) -> list[dict[str, Any]]:
    """F-39 (S-12/F11.3): every dictionary entry of one (vendor, product)
    pair, across every layer of ``index`` (``entries_for_pair`` is an
    existing, read-only ``LocalDictionary`` method — no engine change),
    tagged with which layer answered (``nvd`` / ``motherhacker`` /
    ``<origin>``) so a "known pair, wrong version" record (rehearsal 1: a
    generic ``adobe:after_effects`` pair with 46 CPEs, none matching the
    input's version) is obvious in seconds instead of requiring a second
    tool. ``vendor``/``product`` are normalized the same way ``lookup()``
    does (:func:`cpegen.dictionary.index._dict_key`) so a caller can pass
    raw text. Capped at ``cap`` total across all layers combined."""
    bv, bp = _dict_key(vendor), _dict_key(product)
    out: list[dict[str, Any]] = []
    for name, layer in index.layers():
        fn = getattr(layer, "entries_for_pair", None)
        if fn is None:
            continue
        for entry in fn(bv, bp):
            comps = split_formatted_string(entry.cpe_name)
            if len(comps) != 13:
                continue
            out.append({"cpe": entry.cpe_name, "part": comps[2], "version": comps[5],
                        "deprecated": entry.deprecated, "dictionary": name})
            if len(out) >= cap:
                return out
    return out


def handle_pair(state: WebState, vendor: "str | None", product: "str | None") -> dict[str, Any]:
    """``GET /api/pair?vendor=&product=`` (F-39, S-12/F11.3): the dictionary
    entries behind one pair, for the "top-5 candidates" `cpes` count to
    expand into in the verdict UI."""
    if state.index_loader is None:
        return {"ok": False, "error": "pair: server started without --provider-config support "
                                      "(no IndexLoader — cmd_web always supplies it)"}
    if not vendor or not product:
        return {"ok": False, "error": "pair: vendor and product are both required"}
    try:
        index = state.index_loader.for_origin(None)
    except ResolveError as exc:
        return {"ok": False, "error": f"pair: {exc}"}
    return {"ok": True, "vendor": vendor, "product": product, "entries": pair_entries(index, vendor, product)}


def handle_verdict(state: WebState, payload: dict[str, Any]) -> dict[str, Any]:
    try:
        result = apply_verdict(state.store, state.tracker, state.identity, payload)
    except (VerdictError, TransitionRefused) as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, **result}


def handle_today(state: WebState) -> dict[str, Any]:
    if state.jobs is None or state.settings is None:
        return {"ok": False, "error": "today: server started without --provider-config support "
                                      "(no JobStore/Settings — cmd_web always supplies them)"}
    return {"ok": True, **today_snapshot(state.store, state.tracker, state.jobs, state.settings,
                                         state.identity, state.launcher)}


def handle_jobs_list(state: WebState, record: "str | None") -> dict[str, Any]:
    if state.jobs is None:
        return {"ok": False, "error": "jobs: no JobStore configured for this server"}
    if state.launcher is not None:
        state.launcher.poll()          # F-26: reap/advance the queue on every poll, no timer
    return {"ok": True, "jobs": jobs_list(state.jobs, state.store, record=record)}


def handle_jobs_launch(state: WebState, payload: dict[str, Any]) -> dict[str, Any]:
    """``POST /api/jobs``: queue one launch through the portal's
    :class:`~cpeops.launcher.Launcher` (F-26, S-10b contract §2) — the only
    place a `cpeops batch` subprocess is spawned from the web server."""
    if state.launcher is None:
        return {"ok": False, "error": "jobs: no Launcher configured for this server"}
    record_ids = payload.get("record_ids")
    if isinstance(record_ids, str):
        record_ids = [record_ids]
    if not isinstance(record_ids, list) or not all(isinstance(r, str) for r in record_ids):
        return {"ok": False, "error": "jobs: record_ids must be a string or a list of strings"}
    stage = str(payload.get("stage") or "")
    for rid in record_ids:
        if not state.store.exists(rid):
            return {"ok": False, "error": f"jobs: no record {rid}"}
    try:
        launch = state.launcher.launch(record_ids=record_ids, stage=stage, identity=state.identity,
                                       provider=payload.get("provider"), model=payload.get("model"))
    except LauncherError as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, **launch.to_api(position=state.launcher.position_of(launch))}


def _titles_for(store: RecordStore, record_ids: list[str], *, limit: int = 3) -> str:
    """UX (S-12/F11.3): a short, human label for a launch's selection —
    up to ``limit`` titles, "(+N more)" beyond that. Reporting only: a
    record that no longer exists falls back to its id rather than failing
    the whole launches list."""
    shown = []
    for rid in record_ids[:limit]:
        try:
            shown.append(store.load(rid)["input"])
        except RecordError:
            shown.append(rid)
    text = ", ".join(shown)
    extra = len(record_ids) - len(shown)
    return text + f" (+{extra} more)" if extra > 0 else text


def handle_jobs_launches(state: WebState) -> dict[str, Any]:
    """``GET /api/jobs/launches`` (F-24 complete, S-10b contract §3): every
    launch, most recent first, capped at 50."""
    if state.launcher is None:
        return {"ok": False, "error": "jobs: no Launcher configured for this server"}
    launches = state.launcher.launches()
    for entry in launches:
        entry["titles"] = _titles_for(state.store, entry.get("record_ids") or [])
    return {"ok": True, "launches": launches}


def handle_jobs_launch_log(state: WebState, launch_id: str, tail: int) -> dict[str, Any]:
    """``GET /api/jobs/launches/<launch_id>/log?tail=N`` — read-only, the
    last ``N`` lines (default 40), never the whole log file."""
    if state.launcher is None:
        return {"ok": False, "error": "jobs: no Launcher configured for this server"}
    lines = state.launcher.log_tail(launch_id, tail)
    if lines is None:
        return {"ok": False, "error": f"jobs: no launch {launch_id}"}
    return {"ok": True, "launch_id": launch_id, "tail": tail, "lines": lines}


def _fresh_settings(state: WebState) -> Settings:
    """The providers file as it is on disk *now*. The server loads it once
    at start, but every launched ``cpeops batch`` reads it again: without
    this the Config view showed the start-up model while Enrich ran the one
    in the file. Falls back to the start-up settings if the file no longer
    parses (the view then says so through ``/api/config`` errors elsewhere)."""
    assert state.paths is not None and state.settings is not None
    try:
        return load_settings(state.paths, None if state.settings.is_example else state.settings.source)
    except (ConfigError, yamlish.YamlError, OSError):
        return state.settings


def handle_config(state: WebState) -> dict[str, Any]:
    if state.paths is None or state.settings is None or state.thresholds is None:
        return {"ok": False, "error": "config: server started without --provider-config support"}
    settings = _fresh_settings(state)
    return {"ok": True, "providers_file": str(settings.source),
            **config_snapshot(state.paths, settings, state.thresholds)}


# ------------------------------------------------- models per task (Config)
#
# GET /api/models lists what the local model server offers, so the Config
# view can show a drop-down instead of a hand-typed id. The browser cannot
# ask LM Studio itself (cross-origin), so the portal asks for it, only at
# the base_url already written in the providers file.
#
# POST /api/config/task-model is the single place the portal writes
# configuration: it replaces the value of the one active ``model:`` line of
# one task, keeps every other byte (comments, commented alternatives, line
# endings), leaves a ``.bak`` copy and refuses whenever the file is not in
# the shape it expects.

MODELS_TIMEOUT_S = 3.0
MODEL_PROVIDER_TYPES = ("openai-compatible", "lmstudio")
MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@/?+\-]*$")
_TASKS_HEADER_RE = re.compile(r"^tasks:[ \t]*(#.*)?$")
_TOP_LEVEL_RE = re.compile(r"^[^\s#]")
_TASK_HEADER_RE = re.compile(r"^  ([A-Za-z0-9_\-]+):[ \t]*(#.*)?$")
_MODEL_LINE_RE = re.compile(r"^(    model:[ \t]*)([^\s#]+)[ \t]*(#.*)?$")
_CONFIG_WRITE_LOCK = threading.Lock()


def _model_urls(base_url: str) -> list[tuple[str, str]]:
    base = base_url.rstrip("/")
    root = base[:-3] if base.endswith("/v1") else base
    return [(root + "/api/v0/models", "lmstudio-native"),      # has type and loaded state
            (root + "/v1/models", "openai-compatible")]        # ids only


def list_models(base_url: str, *, timeout: float = MODELS_TIMEOUT_S) -> dict[str, Any]:
    """Models a local server offers, embeddings left out. Tries LM Studio's
    native listing first (it says which model is loaded), then the
    OpenAI-compatible one. Never raises: ``ok: false`` with the last error."""
    import requests
    last = "no base_url"
    for url, kind in _model_urls(base_url):
        try:
            reply = requests.get(url, timeout=timeout)
            reply.raise_for_status()
            data = reply.json().get("data")
            if not isinstance(data, list):
                raise ValueError("reply has no 'data' list")
        except (requests.RequestException, ValueError, AttributeError) as exc:
            last = f"{url}: {exc}"
            continue
        models = []
        for item in data:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            if item.get("type") == "embeddings":
                continue
            models.append({"id": str(item["id"]), "type": item.get("type"), "state": item.get("state")})
        return {"ok": True, "source": kind, "url": url, "models": models}
    return {"ok": False, "error": last}


def handle_models(state: WebState) -> dict[str, Any]:
    """``GET /api/models``: one listing per provider that a task with a
    model points at and that is a local server (has a ``base_url``)."""
    if state.paths is None or state.settings is None:
        return {"ok": False, "error": "models: server started without --provider-config support"}
    settings = _fresh_settings(state)
    providers = settings.section("providers")
    wanted: list[str] = []
    for raw in settings.section("tasks").values():
        if isinstance(raw, dict) and raw.get("model") and raw.get("provider") not in (None, "none"):
            name = str(raw["provider"])
            if name not in wanted:
                wanted.append(name)
    out: dict[str, Any] = {}
    for name in wanted:
        conf = providers.get(name)
        if not isinstance(conf, dict) or conf.get("type") not in MODEL_PROVIDER_TYPES or not conf.get("base_url"):
            out[name] = {"ok": False, "error": "no local model listing for this provider"}
            continue
        out[name] = list_models(str(conf["base_url"]))
    return {"ok": True, "providers": out}


def _replace_task_model(text: str, task: str, model: str, stamp: str) -> tuple[str, str]:
    """``text`` with the active ``model:`` of ``tasks.<task>`` set to
    ``model``; returns ``(new_text, old_model)``. Raises ``ValueError``
    whenever there is not exactly one place to write."""
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.split(newline)
    heads = [i for i, line in enumerate(lines) if _TASKS_HEADER_RE.match(line)]
    if len(heads) != 1:
        raise ValueError(f"expected one top-level 'tasks:' line, found {len(heads)}")
    end = next((i for i in range(heads[0] + 1, len(lines)) if _TOP_LEVEL_RE.match(lines[i])), len(lines))
    task_lines = [i for i in range(heads[0] + 1, end)
                  if (m := _TASK_HEADER_RE.match(lines[i])) and m.group(1) == task]
    if len(task_lines) != 1:
        raise ValueError(f"expected one 'tasks.{task}' entry, found {len(task_lines)}")
    block_end = next((i for i in range(task_lines[0] + 1, end) if _TASK_HEADER_RE.match(lines[i])), end)
    hits = [i for i in range(task_lines[0] + 1, block_end) if _MODEL_LINE_RE.match(lines[i])]
    if len(hits) != 1:
        raise ValueError(f"expected one active 'model:' line under tasks.{task}, found {len(hits)}")
    m = _MODEL_LINE_RE.match(lines[hits[0]])
    old = m.group(2)
    lines[hits[0]] = f"{m.group(1)}{model}   # set from the portal {stamp} (was {old})"
    return newline.join(lines), old


def handle_task_model(state: WebState, payload: dict[str, Any]) -> dict[str, Any]:
    """``POST /api/config/task-model`` ``{task, model}``."""
    if state.paths is None or state.settings is None:
        return {"ok": False, "error": "config: server started without --provider-config support"}
    task = str(payload.get("task") or "").strip()
    model = str(payload.get("model") or "").strip()
    if not MODEL_ID_RE.match(model):
        return {"ok": False, "error": f"config: {model!r} is not a model id this portal will write"}
    with _CONFIG_WRITE_LOCK:
        settings = _fresh_settings(state)
        if settings.is_example:
            return {"ok": False, "error": "config: no config/providers.yml yet (the example file is never written); "
                                         "copy providers.example.yml to providers.yml first"}
        current = settings.section("tasks").get(task)
        if not isinstance(current, dict) or current.get("provider") in (None, "none") or not current.get("model"):
            return {"ok": False, "error": f"config: tasks.{task} has no model to change"}
        source = settings.source
        try:
            before_bytes = source.read_bytes()
            text = before_bytes.decode("utf-8")
            stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d") + f" by {state.identity}"
            new_text, old = _replace_task_model(text, task, model, stamp)
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            return {"ok": False, "error": f"config: {source.name} not written: {exc}"}
        if str(current["model"]) != old.strip("\"'"):
            return {"ok": False, "error": f"config: {source.name} not written: the line found ({old}) is not "
                                         f"the model in use ({current['model']})"}
        if old.strip("\"'") == model:
            return {"ok": True, "task": task, "model": model, "old": old, "changed": False, "file": str(source)}
        # Round trip before touching the file: the new text must parse to the
        # same configuration with only this one value different.
        try:
            expected = yamlish.loads(text)
            expected["tasks"][task]["model"] = model
            if yamlish.loads(new_text) != expected:
                raise ValueError("the edited file would not parse to the same configuration")
        except (yamlish.YamlError, ValueError, KeyError, TypeError) as exc:
            return {"ok": False, "error": f"config: {source.name} not written: {exc}"}
        backup = source.with_name(source.name + ".bak")
        tmp = source.with_name(source.name + ".tmp")
        try:
            backup.write_bytes(before_bytes)
            tmp.write_bytes(new_text.encode("utf-8"))
            os.replace(tmp, source)
        except OSError as exc:
            return {"ok": False, "error": f"config: {source.name} not written: {exc}"}
        state.settings = _fresh_settings(state)
    return {"ok": True, "task": task, "model": model, "old": old, "changed": True,
            "file": str(source), "backup": str(backup)}


class _Handler(BaseHTTPRequestHandler):
    state: WebState  # set by serve()

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            # The browser dropped this poll (refresh, tab closed) — routine
            # for a page that polls every 2.5 s; not worth a traceback.
            pass

    def _send_json(self, obj: dict[str, Any], code: int = 200) -> None:
        self._send(code, json.dumps(obj).encode("utf-8"), "application/json; charset=utf-8")

    def do_GET(self) -> None:  # noqa: N802 (http.server API)
        split = urlsplit(self.path)
        path, query = split.path, parse_qs(split.query)
        if path in ("/", "/index.html"):
            self._send(200, UI_ASSET.read_bytes(), "text/html; charset=utf-8")
            return
        if path in ("/today", "/today.html"):
            self._send(200, TODAY_UI_ASSET.read_bytes(), "text/html; charset=utf-8")
            return
        if path == "/api/queue":
            result = handle_queue(self.state)
            self._send_json(result, 200 if result.get("ok") else 404)
            return
        if path == "/api/candidates":
            result = handle_candidates(self.state)
            self._send_json(result, 200 if result.get("ok") else 404)
            return
        if path == "/api/today":
            self._send_json(handle_today(self.state), 200)
            return
        if path == "/api/pair":
            vendor = (query.get("vendor") or [None])[0]
            product = (query.get("product") or [None])[0]
            result = handle_pair(self.state, vendor, product)
            self._send_json(result, 200 if result.get("ok") else 422)
            return
        if path == "/api/jobs":
            record = (query.get("record") or [None])[0]
            self._send_json(handle_jobs_list(self.state, record), 200)
            return
        if path == "/api/jobs/launches":
            self._send_json(handle_jobs_launches(self.state), 200)
            return
        m = LAUNCH_LOG_RE.match(path)
        if m:
            try:
                tail = int((query.get("tail") or [str(DEFAULT_LOG_TAIL)])[0])
            except ValueError:
                tail = DEFAULT_LOG_TAIL
            result = handle_jobs_launch_log(self.state, m.group(1), tail)
            self._send_json(result, 200 if result.get("ok") else 404)
            return
        if path == "/api/config":
            self._send_json(handle_config(self.state), 200)
            return
        if path == "/api/models":
            self._send_json(handle_models(self.state), 200)
            return
        m = RECORD_ID_RE.match(path)
        if m:
            result = handle_record(self.state, m.group(1))
            self._send_json(result, 200 if result.get("ok") else 404)
            return
        self._send_json({"ok": False, "error": "not found"}, 404)

    def do_POST(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        if path not in ("/api/verdict", "/api/jobs", "/api/config/task-model"):
            self._send_json({"ok": False, "error": "not found"}, 404)
            return
        length = int(self.headers.get("Content-Length") or 0)
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            self._send_json({"ok": False, "error": "invalid JSON"}, 400)
            return
        if path == "/api/verdict":
            result = handle_verdict(self.state, payload)
        elif path == "/api/config/task-model":
            result = handle_task_model(self.state, payload if isinstance(payload, dict) else {})
        else:
            result = handle_jobs_launch(self.state, payload)
        self._send_json(result, 200 if result.get("ok") else 422)

    def log_message(self, fmt: str, *args) -> None:  # quiet by default
        pass


def serve(queue_path: "Path | str | None", identity: str, store: RecordStore, tracker: Tracker,
          *, candidates: bool = False, port: int = 8766,
          jobs: "JobStore | None" = None, paths: "Paths | None" = None,
          settings: "Settings | None" = None, thresholds: "Thresholds | None" = None,
          provider_config: "str | None" = None, index_loader: "IndexLoader | None" = None) -> None:
    """Blocking server loop; Ctrl+C stops it (every verdict is already on
    disk — ``Tracker.transition`` saves before returning). ``queue_path``
    and ``candidates`` may both be given: the UI shows both tabs (§10.2).
    Neither is required any more (F10.7): the Today view (``/today``) and
    its API work with no ``--queue``/``--candidates`` at all. ``jobs`` /
    ``paths`` / ``settings`` / ``thresholds`` back the Today view and
    ``/api/config``; ``cmd_web`` always supplies them — they are optional
    here only so a verdict-only embedder (and the older tests) need not
    build a JobStore/Settings just to answer ``/api/verdict``. When
    ``paths`` is given, a :class:`~cpeops.launcher.Launcher` is built for
    ``POST /api/jobs`` (F-26, S-10b contract §2), sized from
    ``settings.policy.launch_max_concurrent`` when ``settings`` is given
    too (default 1)."""
    identity = (identity or "").strip()
    if not identity:
        raise WebError("web: --identity is required")
    qs = QueueState.load(queue_path, identity, store, tracker) if queue_path else None
    cs = CandidatesState(store, tracker, identity) if candidates else None
    launcher = (Launcher(paths=paths, max_concurrent=(settings.policy.launch_max_concurrent if settings else 1),
                        jobs=jobs, provider_config=provider_config)
               if paths is not None else None)
    state = WebState(store=store, tracker=tracker, identity=identity, queue=qs, candidates=cs,
                     jobs=jobs, paths=paths, settings=settings, thresholds=thresholds, launcher=launcher,
                     index_loader=index_loader)
    handler = type("BoundHandler", (_Handler,), {"state": state})
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    print(f"cpeops web — identity: {identity}")
    if qs is not None:
        snapshot = qs.queue_snapshot()
        print(f"  queue:      {qs.queue_path} — {snapshot['total']} row(s), "
              f"{snapshot['blind_closed']} blind-closed, {snapshot['done']} assisted-done, "
              f"{len(snapshot['pending'])} pending")
    if cs is not None:
        snapshot = cs.candidates_snapshot()
        print(f"  candidates: {snapshot['total']} in CANDIDATE")
    print(f"  open:       http://127.0.0.1:{port}/         (verdict queues; Ctrl+C to stop)")
    print(f"  today:      http://127.0.0.1:{port}/today    (operating view: candidates, "
          f"resolved for free, in pipeline, workers, usage, config)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


__all__ = ["CandidatesState", "QueueState", "WebError", "WebState", "apply_verdict", "config_snapshot",
           "handle_candidates", "handle_config", "handle_jobs_launch", "handle_jobs_launch_log",
           "handle_jobs_launches", "handle_jobs_list", "handle_queue", "handle_record", "handle_today",
           "handle_verdict", "in_pipeline_items", "jobs_list", "record_view", "resolved_for_free_items",
           "serve", "today_snapshot", "workers_items"]
