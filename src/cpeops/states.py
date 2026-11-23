"""The record state machine (ARCHITECTURE.md §7) loaded from ``templates/states.yml``.

``states.yml`` is the single source: states, the allowed transitions
with their actor and guard names, the closed reason vocabularies and the
write authority. :func:`StateMachine.guard` refuses anything not listed,
and every guard name in the file must map to a check implemented here —
an unknown guard is a load-time error, never a transition that passes
because nobody checked it.

Guard context (``ctx``) carries what a check needs beyond the record:

``identity``     who acts (human / ingest / integrity identity string)
``at``           UTC timestamp of the transition
``reason``       closed-vocabulary reason for the target state
``reopen``       True when the pipeline was invoked with ``--reopen``
``thresholds``   :class:`cpeops.config.Thresholds` (all_components_resolved)
``index_has_cpe`` callable(cpe) -> bool (index_has_cpe)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from cpegen.validator import validate_formatted_string

from . import yamlish
from .config import ACTIVE_COMPONENTS
from .records import components_of, cpe_under_test

ACTORS = ("pipeline", "human", "ingest", "integrity", "render")
# States an enrichment stage (L1 / L2) may run on: PENDING directly,
# UNRESOLVED and UNVERIFIED after a reopen (UNVERIFIED joined the list in
# session 4a, ARCHITECTURE.md §11.13.2 — before it, UNVERIFIED had no way
# back into the pipeline at all).
ENRICHABLE_STATES = ("PENDING", "UNRESOLVED", "UNVERIFIED")
EVIDENCE_SOURCES = ("search-heuristic", "agent-")


class StatesError(ValueError):
    """``states.yml`` is malformed or names a guard this module lacks."""


@dataclass(frozen=True)
class Transition:
    frm: str
    to: str
    actor: str
    guards: tuple[str, ...]


@dataclass
class GuardResult:
    ok: bool
    transition: Transition | None
    failures: list[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        return self.ok


# ---------------------------------------------------------------- guards

def _has_evidence_verified(component: dict[str, Any]) -> bool:
    evidence = component.get("evidence") or []
    return any(isinstance(e, dict) and e.get("verified") is True for e in evidence)


def g_all_components_resolved(record, ctx, to) -> str | None:
    thresholds = ctx.get("thresholds")
    if thresholds is None:
        return "all_components_resolved: no thresholds in context"
    for name in ACTIVE_COMPONENTS:
        comp = record.get(name) or {}
        value = comp.get("value")
        if value is None:
            return f"all_components_resolved: {name} undetermined"
        needed = thresholds.resolve(name)
        conf = float(comp.get("confidence") or 0.0)
        if name == "version" and value == "*":
            conf = 1.0
        if conf < needed:
            return f"all_components_resolved: {name} confidence {conf:.2f} < {needed:.2f}"
    cpe = record.get("cpe")
    if not cpe or not validate_formatted_string(cpe).ok:
        return "all_components_resolved: bound CPE missing or invalid"
    version_source = (record.get("match") or {}).get("version_source")
    if record["version"].get("value") != "*" and version_source not in ("dict", "range"):
        return f"all_components_resolved: version_source {version_source!r} not in (dict, range)"
    return None


def g_candidates_listed(record, ctx, to) -> str | None:
    if record.get("candidates") or ctx.get("reason"):
        return None
    return "candidates_listed: no candidates and no reason"


def g_evidence_complete(record, ctx, to) -> str | None:
    for name, comp in components_of(record).items():
        source = comp.get("source") or ""
        if source.startswith(EVIDENCE_SOURCES) and not _has_evidence_verified(comp):
            return f"evidence_complete: {name} ({source}) has no verified evidence"
    return None


def g_rubric_candidate_ok(record, ctx, to) -> str | None:
    gates = (record.get("rubric") or {}).get("gates") or {}
    if gates.get("candidate_ok") is True:
        return None
    blocking = gates.get("blocking") or []
    return "rubric_candidate_ok: gate closed" + (f" (blocking {', '.join(blocking)})" if blocking else "")


def g_cpe_valid(record, ctx, to) -> str | None:
    cpe = cpe_under_test(record, to)
    if not cpe:
        return "cpe_valid: no CPE on the record"
    result = validate_formatted_string(cpe)
    if not result.ok:
        return f"cpe_valid: {cpe} fails the validator ({'; '.join(result.errors[:2])})"
    return None


def g_identity_present(record, ctx, to) -> str | None:
    if not (ctx.get("identity") or "").strip():
        return "identity_present: no identity"
    if not (ctx.get("at") or "").strip():
        return "identity_present: no timestamp"
    return None


def reason_base(reason: str | None) -> str:
    """The closed-vocabulary part of a reason. A reason may carry one
    qualifier after a colon (``l2_failed:product``, ARCHITECTURE.md §4.4);
    only the base is checked against ``states.yml`` (decision 2026-08-22,
    session 2)."""
    return (reason or "").strip().split(":", 1)[0]


def g_reason_present(record, ctx, to) -> str | None:
    reason = (ctx.get("reason") or "").strip()
    if not reason:
        return "reason_present: no reason"
    vocab = ctx.get("_reason_vocabulary")
    if vocab is not None and reason_base(reason) not in vocab:
        return f"reason_present: {reason!r} not in {sorted(vocab)}"
    return None


def g_index_has_cpe(record, ctx, to) -> str | None:
    fn = ctx.get("index_has_cpe")
    if not callable(fn):
        return "index_has_cpe: no index configured in context"
    cpe = cpe_under_test(record, to)
    if not cpe:
        return "index_has_cpe: no CPE on the record"
    return None if fn(cpe) else f"index_has_cpe: {cpe} not found by the index"


def g_reopen_flag(record, ctx, to) -> str | None:
    return None if ctx.get("reopen") is True else "reopen_flag: not a reopen"


def g_assisted_stamp_ok(record, ctx, to) -> str | None:
    """F10.5 (D-16): ``record.assisted`` exists, ``pipeline_version`` is a
    non-empty string, ``accepted_as_is`` is a bool, and its ``identity``
    matches the transition's — the stamp must be written before the guard
    runs (``cpeops.verdict.stamp``, then the self-transition)."""
    assisted = record.get("assisted")
    if not isinstance(assisted, dict):
        return "assisted_stamp_ok: record.assisted missing"
    if not str(assisted.get("pipeline_version") or "").strip():
        return "assisted_stamp_ok: pipeline_version missing or empty"
    if not isinstance(assisted.get("accepted_as_is"), bool):
        return "assisted_stamp_ok: accepted_as_is must be a boolean"
    identity = str(assisted.get("identity") or "")
    if not identity or identity != (ctx.get("identity") or ""):
        return "assisted_stamp_ok: assisted.identity does not match the transition's identity"
    return None


GUARDS: dict[str, Callable[[dict, dict, str], str | None]] = {
    "all_components_resolved": g_all_components_resolved,
    "candidates_listed": g_candidates_listed,
    "evidence_complete": g_evidence_complete,
    "rubric_candidate_ok": g_rubric_candidate_ok,
    "cpe_valid": g_cpe_valid,
    "identity_present": g_identity_present,
    "reason_present": g_reason_present,
    "index_has_cpe": g_index_has_cpe,
    "reopen_flag": g_reopen_flag,
    "assisted_stamp_ok": g_assisted_stamp_ok,
}


# --------------------------------------------------------------- machine

@dataclass
class StateMachine:
    states: dict[str, dict[str, Any]]
    transitions: list[Transition]
    reasons: dict[str, list[str]]
    write_authority: dict[str, list[str]]
    source: Path | None = None

    @classmethod
    def load(cls, path: Path | str) -> "StateMachine":
        raw = yamlish.load(path)
        if not isinstance(raw, dict) or raw.get("version") != 1:
            raise StatesError(f"{path}: expected a version 1 mapping")
        states = raw.get("states")
        if not isinstance(states, dict) or not states:
            raise StatesError(f"{path}: 'states' is required")
        transitions: list[Transition] = []
        for i, t in enumerate(raw.get("transitions") or []):
            if not isinstance(t, dict):
                raise StatesError(f"{path}: transition #{i} is not a mapping")
            frm, to, actor = t.get("from"), t.get("to"), t.get("actor")
            guards = tuple(t.get("guards") or [])
            for name, label in ((frm, "from"), (to, "to")):
                if name not in states:
                    raise StatesError(f"{path}: transition #{i} {label}={name!r} is not a state")
            if actor not in ACTORS:
                raise StatesError(f"{path}: transition #{i} actor {actor!r} unknown")
            for g in guards:
                if g not in GUARDS:
                    raise StatesError(f"{path}: transition #{i} names guard {g!r}, "
                                      f"which cpeops.states does not implement")
            transitions.append(Transition(frm, to, actor, guards))
        if not transitions:
            raise StatesError(f"{path}: no transitions")
        reasons = {k: list(v or []) for k, v in (raw.get("reasons") or {}).items()}
        authority = {k: list(v or []) for k, v in (raw.get("write_authority") or {}).items()}
        return cls(states, transitions, reasons, authority, Path(path))

    # queries -----------------------------------------------------------

    def is_state(self, name: str) -> bool:
        return name in self.states

    def is_terminal(self, name: str) -> bool:
        return bool(self.states.get(name, {}).get("terminal"))

    def is_reopenable(self, name: str) -> bool:
        return bool(self.states.get(name, {}).get("reopenable"))

    def find(self, frm: str, to: str, actor: str) -> Transition | None:
        for t in self.transitions:
            if t.frm == frm and t.to == to and t.actor == actor:
                return t
        return None

    def allowed(self, frm: str, to: str, actor: str) -> bool:
        return self.find(frm, to, actor) is not None

    def reason_vocabulary(self, frm: str, to: str) -> list[str] | None:
        """Closed reasons for ``to`` (``<to>_FROM_<frm>`` wins when present);
        ``None`` when the state has no vocabulary (any non-empty reason)."""
        specific = self.reasons.get(f"{to}_FROM_{frm}")
        if specific is not None:
            return specific
        return self.reasons.get(to)

    def resting_reason_vocabulary(self, state: str) -> list[str] | None:
        """Every reason a record may carry while *in* ``state``: the state's
        own vocabulary plus every ``<state>_FROM_<x>`` one (a self-transition
        leaves its scoped reason on the record — D-16 verdicts). ``None``
        when nothing constrains it. Used by ``audit --integrity``."""
        own = self.reasons.get(state)
        scoped = [v for k, v in self.reasons.items() if k.startswith(f"{state}_FROM_")]
        if own is None and not scoped:
            return None
        out: list[str] = list(own or [])
        for vocab in scoped:
            out.extend(r for r in vocab if r not in out)
        return out

    def guard(self, frm: str, to: str, actor: str, record: dict[str, Any] | None = None,
              ctx: dict[str, Any] | None = None) -> GuardResult:
        """Refuse anything not listed; run every guard of the listed transition."""
        if frm not in self.states:
            return GuardResult(False, None, [f"unknown state {frm!r}"])
        if to not in self.states:
            return GuardResult(False, None, [f"unknown state {to!r}"])
        transition = self.find(frm, to, actor)
        if transition is None:
            return GuardResult(False, None, [f"transition {frm} -> {to} by {actor} is not allowed"])
        ctx = dict(ctx or {})
        ctx["_reason_vocabulary"] = self.reason_vocabulary(frm, to)
        failures = []
        for name in transition.guards:
            failure = GUARDS[name](record or {}, ctx, to)
            if failure:
                failures.append(failure)
        return GuardResult(not failures, transition, failures)
