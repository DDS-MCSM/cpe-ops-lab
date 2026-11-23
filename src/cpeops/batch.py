"""Batch runner — the pipeline over many records without repeating work (ARCHITECTURE.md §4.8, §4.9).

Domain. Run L0 (and, on request or by policy, L2 + resolve-again) over
thousands of inputs, survive interruption, never produce a row for
something that was not actually processed, and never spend beyond the
run's budget.

Implementation, per run (``BatchRunner.run``):

- **Inputs** (``--input``): a CSV with a ``title``/``input`` header
  column, a JSONL of ``{"input": …}`` objects, or a header-less gold CSV
  (``title,annotated``) of which only the title is read — gold
  annotations never enter a record (frozen split rule, §11.11.4).
  Optional ``vendor / product / version / update / target_sw`` columns
  are reader-extracted entities; storing them requires
  ``entities_source`` (``agent-L2:<provider>/<model>`` or
  ``human:<identity>``) and they are written as proposals — for an
  ``agent-*`` source with the input as their (unverified) evidence and
  the unverified cap, so they can never resolve on their own. This is
  what lets the old ``results.csv`` (reader + notary) be replayed through
  the new L0 for the M1x parity gate. Missing records are created PENDING;
  existing ones are never overwritten.
- **Selection**: ``--records <ids>`` and/or the input's records, ``--limit``.
  A record in a terminal state is skipped unless ``--reopen``
  (``reopen_dictionary_refresh``); a record already processed by this
  batch (a ``done`` job for its stage with the same ``batch_id``) is
  skipped — that is what makes a killed run resumable by rerunning the
  same command. ``batch_id`` defaults to a deterministic id of the
  selection (stage + origin + input path / record ids); ``--batch-id``
  overrides.
- **Stages** = the entry point of the chain; ``policy.auto_enrich`` says
  how far the chain runs (decision 2026-08-24, session 4a, §11.13.3):

  ==========  ======================================================
  ``--stage`` what runs
  ==========  ======================================================
  ``l0``      one L0 pass (:mod:`cpeops.resolve`), then — on records L0
              left askable — L1 when ``auto_enrich`` is ``l1`` or
              ``l1+l2``, then L2 + resolve-again when it is ``l1+l2``
  ``l1``      one L1 pass (:mod:`cpeops.enrich.l1`: search, hints,
              URLs), then L2 + resolve-again when ``auto_enrich`` is
              ``l1+l2``
  ``l2``      L2 over the askable components (:mod:`cpeops.enrich.l2`,
              URLs from ``enrichment.l1`` when L1 has run, the input
              alone otherwise) followed by resolve-again (§4.5)
  ==========  ======================================================

  One job per (record, stage), ``trigger.kind = batch`` + ``batch_id``.
- **Budget**: ``policy.budget.tokens_per_run`` is enforced across the run
  from the jobs ledger (sum over this batch's jobs): before an L2 pass,
  when spent + the configured estimate would exceed it, the run stops
  cleanly — the remaining records are untouched and the report says so.
- **Atomicity / idempotence**: each record is written atomically after
  each stage (RecordStore), transitions through the tracker, jobs
  append-only. Same record + same caches → same output.
- **Capture** (§11.11.3): L2 answers are captured by default to
  ``data/captures/<batch_id>.json`` (``--no-capture`` to disable).
- **Zero processed records**: an error (nothing written) unless every skip
  is accounted for by a legitimate reason -- terminal, already done by this
  batch, or (L2 only) nothing askable because every component already has a
  dictionary value and the record is waiting on a human verdict (F-34,
  S-12/F11.3). In that case ``run()`` returns normally with
  ``BatchReport.zero_reason`` set instead of raising, so a portal launch can
  report ``skipped`` rather than ``failed``. The tracker is still rendered
  at the end (and every ``render_every`` records otherwise);
  ``sweep_stale`` runs first.
"""

from __future__ import annotations

import csv
import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable

from cpegen.goldset import load_gold
from cpegen.wfn import normalize_raw

from .config import Paths, Policy, Thresholds
from .enrich.l1 import L1_COMPONENTS, L1Outcome, L1Runner
from .enrich.l2 import L2Runner, askable_components
from .jobs import JobStore, tokens_of
from .records import RecordError, RecordStore, new_record
from .resolve import L0Outcome, L0Runner, QUERY_MODES, ResolveError
from .states import ENRICHABLE_STATES, StateMachine
from .tracker import Tracker, TrackerError, TransitionRefused, write_tracker

STAGES = ("l0", "l1", "l2")
ENTITY_COLUMNS = ("vendor", "product", "version", "update", "target_sw")
TITLE_COLUMNS = ("title", "input")


class BatchError(ValueError):
    """The batch cannot run as asked (bad input, nothing to do)."""


@dataclass
class InputRow:
    text: str
    entities: dict[str, str] = field(default_factory=dict)


def load_inputs(path: Path | str) -> list[InputRow]:
    """See the module doc. Raises :class:`BatchError` on an empty file."""
    path = Path(path)
    if not path.is_file():
        raise BatchError(f"input not found: {path}")
    rows: list[InputRow] = []
    if path.suffix.lower() in (".jsonl", ".ndjson", ".json"):
        with open(path, encoding="utf-8") as fh:
            for n, raw in enumerate(fh, 1):
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                except json.JSONDecodeError as exc:
                    raise BatchError(f"{path}:{n}: not JSON ({exc})") from exc
                if not isinstance(obj, dict):
                    raise BatchError(f"{path}:{n}: not an object")
                text = next((str(obj[k]) for k in TITLE_COLUMNS if obj.get(k)), "")
                if not text.strip():
                    continue
                ents = {k: str(obj[k]).strip() for k in ENTITY_COLUMNS if obj.get(k) not in (None, "")}
                rows.append(InputRow(text.strip(), ents))
    else:
        with open(path, newline="", encoding="utf-8") as fh:
            first = fh.readline()
        header = [h.strip().lower() for h in next(csv.reader([first]))] if first else []
        if any(h in TITLE_COLUMNS for h in header):
            with open(path, newline="", encoding="utf-8") as fh:
                reader = csv.DictReader(fh)
                for row in reader:
                    row = {(k or "").strip().lower(): (v or "") for k, v in row.items()}
                    text = next((row[k] for k in TITLE_COLUMNS if row.get(k)), "")
                    if not text.strip():
                        continue
                    ents = {k: row[k].strip() for k in ENTITY_COLUMNS if row.get(k, "").strip()}
                    rows.append(InputRow(text.strip(), ents))
        else:
            # header-less gold CSV: titles only, annotations deliberately ignored
            for g in load_gold(path):
                if g.title.strip():
                    rows.append(InputRow(g.title.strip()))
    if not rows:
        raise BatchError(f"{path}: no inputs")
    return rows


def default_batch_id(stage: str, origin: str | None, input_path: Path | str | None,
                     record_ids: Iterable[str] | None) -> str:
    h = hashlib.sha1()
    h.update(f"{stage}|{origin or ''}|{Path(input_path).name if input_path else ''}|".encode("utf-8"))
    for rid in sorted(record_ids or []):
        h.update(rid.encode("utf-8"))
    return f"{stage}-{h.hexdigest()[:12]}"


def prefill_entities(record: dict[str, Any], entities: dict[str, str], source: str,
                     unverified_cap: float) -> list[str]:
    """Write reader-extracted entities as proposals (module doc). Returns
    the components written. Values are ``normalize_raw`` (the WFN form the
    old pipeline bound); an ``agent-*`` source gets the input as
    unverified evidence and the unverified cap; ``human:*`` needs none and
    keeps 1.0 (a human verdict is not capped)."""
    written = []
    is_agent = source.startswith("agent-")
    evidence = ([{"url": f"input:{record['input_id']}", "snippet": record["input"], "verified": False}]
                if is_agent else None)
    confidence = unverified_cap if is_agent else 1.0
    for name in ENTITY_COLUMNS:
        value = entities.get(name)
        if not value:
            continue
        record[name] = {"value": normalize_raw(value), "source": source, "confidence": confidence,
                        "evidence": evidence,
                        "note": "supplied with the input (reader extraction); unverified" if is_agent else None}
        written.append(name)
    return written


@dataclass
class BatchReport:
    batch_id: str
    stage: str
    created: int = 0
    processed: int = 0
    skipped_terminal: int = 0
    skipped_done: int = 0
    skipped_other: int = 0
    skipped_nothing_askable: int = 0
    stopped: str | None = None
    remaining: int = 0
    tokens: int = 0
    states: dict[str, int] = field(default_factory=dict)
    outcomes: list[dict[str, Any]] = field(default_factory=list)
    capture: str | None = None
    notes: list[str] = field(default_factory=list)
    zero_reason: str | None = None

    def to_text(self) -> str:
        lines = [f"batch {self.batch_id} stage={self.stage}: processed {self.processed}, created {self.created}, "
                 f"skipped terminal {self.skipped_terminal}, already done {self.skipped_done}, "
                 f"nothing askable {self.skipped_nothing_askable}, other {self.skipped_other}, "
                 f"tokens {self.tokens}"]
        if self.zero_reason:
            lines.append(f"skipped: {self.zero_reason} — nothing written")
        if self.stopped:
            lines.append(f"stopped: {self.stopped} ({self.remaining} record(s) untouched)")
        for state, n in sorted(self.states.items()):
            lines.append(f"  {state}: {n}")
        for note in self.notes:
            lines.append(f"  note: {note}")
        if self.capture:
            lines.append(f"capture: {self.capture}")
        return "\n".join(lines) + "\n"


@dataclass
class BatchRunner:
    paths: Paths
    store: RecordStore
    tracker: Tracker
    jobs: JobStore
    machine: StateMachine
    thresholds: Thresholds
    policy: Policy
    l0: L0Runner
    l2_factory: Callable[[dict[str, Any]], L2Runner] | None = None   # (trigger) -> runner
    l1_factory: Callable[[dict[str, Any]], L1Runner] | None = None   # (trigger) -> runner
    clock: Callable[[], datetime] | None = None
    log: Callable[[str], None] = lambda msg: None
    render_every: int = 50
    estimate_tokens_per_l2_record: int = 0

    def _now(self) -> datetime | None:
        return self.clock() if self.clock else None

    # ---------------------------------------------------------------- setup

    def ensure_records(self, rows: list[InputRow], origin: str, *, entities_source: str | None,
                       report: BatchReport) -> list[str]:
        """Create missing PENDING records for ``rows`` (in input order,
        deduplicated by ``input_id``). Returns the ids in that order."""
        if any(r.entities for r in rows) and not entities_source:
            raise BatchError("the input carries vendor/product/version columns: say where they come from "
                             "with --entities-source agent-L2:<provider>/<model> (or human:<identity>)")
        if entities_source and not (entities_source.startswith("agent-L2:") or entities_source.startswith("human:")):
            raise BatchError(f"--entities-source must be agent-L2:<provider>/<model> or human:<identity>, "
                             f"got {entities_source!r}")
        cap = float(self.thresholds.section("l2").get("unverified_cap", 0.40))
        ids: list[str] = []
        seen: set[str] = set()
        for row in rows:
            try:
                record = new_record(row.text, origin=origin, now=self._now())
            except RecordError as exc:
                report.notes.append(f"skipped input {row.text[:60]!r}: {exc}")
                continue
            rid = record["input_id"]
            if rid in seen:
                report.skipped_other += 1
                continue
            seen.add(rid)
            ids.append(rid)
            if self.store.exists(rid):
                continue
            if row.entities and entities_source:
                prefill_entities(record, row.entities, entities_source, cap)
            self.store.save(record, now=self._now())
            report.created += 1
        return ids

    # ------------------------------------------------------------------ run

    def _enrichable(self, record: dict[str, Any], components: "tuple[str, ...] | None" = None) -> bool:
        """Is there anything for L1 / L2 to ask about this record? The
        record must be in an enrichable state and have at least one
        askable component (§11.13.1); ``components`` narrows the question
        to the ones a stage can answer (L1 hints vendor and product only,
        §4.3)."""
        if record.get("state") not in ENRICHABLE_STATES:
            return False
        askable = askable_components(record, self.thresholds)
        return bool([c for c in askable if components is None or c in components])

    def spent(self, batch_id: str) -> int:
        return self.jobs.spent_in_batch(batch_id)["tokens"]

    def _budget_stop(self, batch_id: str, tokens_per_run: int | None, estimate: int) -> str | None:
        if tokens_per_run is None:
            return None
        spent = self.spent(batch_id)
        if spent + estimate > tokens_per_run:
            return f"budget: tokens_per_run {tokens_per_run} would be exceeded ({spent} spent, next pass ≈ {estimate})"
        return None

    def run(self, record_ids: list[str], *, stage: str, batch_id: str, reopen: bool = False,
            query_mode: str = "auto", limit: int | None = None, identity: str | None = None,
            report: BatchReport | None = None) -> BatchReport:
        if stage not in STAGES:
            raise BatchError(f"--stage must be one of {STAGES}")
        if query_mode not in QUERY_MODES:
            raise BatchError(f"--query-mode must be one of {QUERY_MODES}")
        report = report or BatchReport(batch_id, stage)
        trigger = {"kind": "batch", "identity": identity, "batch_id": batch_id}
        self.l0.trigger = dict(trigger)
        auto = self.policy.auto_enrich
        # The stage is the entry point of the chain; policy.auto_enrich
        # decides how far it runs (decision 2026-08-24, session 4a, §11.13.3).
        run_l1 = stage == "l1" or (stage == "l0" and auto in ("l1", "l1+l2"))
        run_l2 = stage == "l2" or (stage in ("l0", "l1") and auto == "l1+l2")
        if stage == "l1" and self.l1_factory is None:
            raise BatchError("stage l1 needs a search provider (L1 runner not configured: "
                             "set search.provider in config/providers.yml)")
        if run_l1 and self.l1_factory is None:
            run_l1 = False
            report.notes.append(f"policy.auto_enrich = {auto}: no search provider configured "
                                f"(search.provider = none), L1 skipped")
        if run_l2 and self.l2_factory is None:
            raise BatchError("stage l2 / auto_enrich l1+l2 need a provider (L2 runner not configured)")
        l1 = self.l1_factory(trigger) if run_l1 and self.l1_factory else None
        l2 = self.l2_factory(trigger) if run_l2 and self.l2_factory else None
        if l2 is not None and l2.capture is not None:
            report.capture = str(l2.capture.path)
        elif l1 is not None and getattr(l1, "capture", None) is not None:
            report.capture = str(l1.capture.path)

        swept = self.jobs.sweep_stale(now=self._now())
        if swept:
            report.notes.append(f"{len(swept)} stale running job(s) marked failed: timeout")
        tokens_per_run = self.policy.budget.tokens_per_run
        estimate = self.estimate_tokens_per_l2_record or self.policy.estimate_l2_tokens_per_call * 3

        todo = list(record_ids)
        if limit is not None:
            todo = todo[:max(0, int(limit))]
        since_render = 0
        for n, rid in enumerate(todo):
            try:
                record = self.store.load(rid)
            except RecordError as exc:
                report.skipped_other += 1
                report.notes.append(f"{rid}: {exc}")
                continue
            state = record.get("state")
            if self.machine.is_terminal(state) and not (reopen and self.machine.is_reopenable(state)):
                report.skipped_terminal += 1
                continue
            if state not in ENRICHABLE_STATES + ("RESOLVED",):
                report.skipped_other += 1
                report.notes.append(f"{rid}: {state} is not a pipeline state for {stage}")
                continue
            if self.jobs.done_for(rid, stage, batch_id) and not reopen:
                report.skipped_done += 1
                continue
            if state in ("UNRESOLVED", "UNVERIFIED") and stage == "l0" and not reopen:
                report.skipped_other += 1
                report.notes.append(f"{rid}: {state} needs --reopen for L0")
                continue

            outcome: L0Outcome | None = None
            l1_outcome: L1Outcome | None = None
            l2_status: list[str] = []
            if stage == "l0":
                try:
                    outcome = self.l0.resolve(record, query_mode=query_mode, reopen=reopen)
                except (TransitionRefused, ResolveError, RecordError) as exc:
                    report.skipped_other += 1
                    report.notes.append(f"{rid}: {exc}")
                    continue
            elif state == "RESOLVED":                    # --reopen on a resolved record: reopen, then enrich
                self.tracker.transition(record, "PENDING", actor="pipeline",
                                        reason="reopen_dictionary_refresh", ctx={"reopen": True},
                                        now=self._now())
            if l1 is not None and self._enrichable(record, L1_COMPONENTS):
                try:
                    l1_outcome = l1.enrich_record(record)
                except (TransitionRefused, RecordError) as exc:
                    report.skipped_other += 1
                    report.notes.append(f"{rid}: L1: {exc}")
                    continue
            needs_l2 = l2 is not None and self._enrichable(record)
            if needs_l2 and l2 is not None:
                stop = self._budget_stop(batch_id, tokens_per_run, estimate)
                if stop:
                    report.stopped = stop
                    report.remaining = len(todo) - n
                    break
                try:
                    # urls=None: whatever L1 found for this record (§4.3);
                    # with no L1 run the runner falls back to the input alone.
                    outcomes = l2.enrich_record(record)
                except (TransitionRefused, RecordError) as exc:
                    report.skipped_other += 1
                    report.notes.append(f"{rid}: L2: {exc}")
                    continue
                l2_status = [f"{o.component}:{o.status}" for o in outcomes]
            if l2 is not None and getattr(l2, "last_resolve_again", None) is not None and l2_status:
                outcome = l2.last_resolve_again             # the L2 runner ran the §4.5 tail itself
            elif stage == "l2" and not l2_status:
                # nothing was missing (e.g. a run killed after L2 wrote the components but
                # before resolve-again): run the tail now, once, so the batch completes
                if record.get("state") == "PENDING" and all(
                        (record.get(k) or {}).get("value") for k in ("vendor", "product")):
                    try:
                        outcome = self.l0.resolve(record, query_mode="entities" if query_mode == "auto" else query_mode)
                    except (TransitionRefused, ResolveError, RecordError) as exc:
                        report.notes.append(f"{rid}: resolve-again: {exc}")
                else:
                    report.skipped_nothing_askable += 1
                    report.notes.append(f"{rid}: nothing to do at stage l2 ({record.get('state')}, "
                                        f"no askable component — every component already has a "
                                        f"dictionary value; this needs a human verdict, not another L2 call)")
                    continue
            elif stage == "l1" and l1_outcome is None:
                # Not reclassified as skipped_nothing_askable (F-34): unlike the L2 case
                # above, an L1 pass that produced no outcome is usually a configuration
                # gap (search.provider: session, nothing imported -- the trial RAW-100
                # case F-24 was written for), not "already fully valued, awaiting a
                # verdict" -- it should stay diagnosable as a failure.
                report.skipped_other += 1
                report.notes.append(f"{rid}: nothing to do at stage l1 ({record.get('state')}, "
                                    f"no askable component)")
                continue
            report.processed += 1
            final_state = record.get("state") or ""
            report.states[final_state] = report.states.get(final_state, 0) + 1
            report.outcomes.append({"input_id": rid, "state": final_state, "reason": record.get("state_reason"),
                                    "rule": outcome.rule if outcome else None, "cpe": record.get("cpe"),
                                    "l1": l1_outcome.status if l1_outcome else None,
                                    "l2": l2_status})
            self.log(f"{rid}\t{final_state}\t{record.get('state_reason') or ''}\t"
                     f"{(outcome.rule if outcome else '') or ''}\t{record.get('cpe') or ''}"
                     + (f"\tl1:{l1_outcome.status}" if l1_outcome else "")
                     + (("\t" + ",".join(l2_status)) if l2_status else ""))
            since_render += 1
            if self.render_every and since_render >= self.render_every:
                self._render()
                since_render = 0
        report.tokens = self.spent(batch_id)
        if report.processed == 0:
            # F-34: zero processed is not automatically a failure. When every
            # skip is accounted for by a legitimate reason -- the record is
            # already terminal, this batch already touched it, or (L2 only)
            # every component already has a dictionary value and the record
            # is just waiting on a human verdict -- there is nothing wrong,
            # just nothing to do; exit clean so a launch can report "skipped"
            # rather than "failed" (never red for a non-error). Any other
            # skip reason (skipped_other: a raised exception, a genuine
            # configuration gap) still raises, unchanged from before.
            accounted = report.skipped_terminal + report.skipped_done + report.skipped_nothing_askable
            if report.skipped_other == 0 and accounted > 0:
                reasons = []
                if report.skipped_nothing_askable:
                    reasons.append("nothing askable — dictionary already proposed, needs a verdict")
                if report.skipped_done:
                    reasons.append("already done")
                if report.skipped_terminal:
                    reasons.append("terminal")
                report.zero_reason = "; ".join(reasons)
                self._render()
                return report
            raise BatchError("zero records processed (nothing eligible: terminal states, already done in this "
                             "batch, or refused) — nothing written")
        self._render()
        return report

    def _render(self) -> None:
        try:
            write_tracker(self.paths.tracker_md, self.store.iter_records(), self.machine,
                          calibrated=self.thresholds.calibrated, now=self._now())
        except TrackerError:
            pass


__all__ = ["BatchError", "BatchReport", "BatchRunner", "ENRICHABLE_STATES", "InputRow", "STAGES",
           "default_batch_id",
           "load_inputs", "prefill_entities"]
