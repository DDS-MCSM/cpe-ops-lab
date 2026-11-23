"""The human verdict over a record's components (ARCHITECTURE.md §11.14, D-16)
and, since F10.6 (session-6b-contract.md §10), the verdict over a generated
CPE proposal.

A component verdict is an audited self-transition plus a stamp
(``record.assisted``) — never a state change (§11.14.1): the state still
says what the *pipeline* established, the stamp says a human looked and
what they did.

- **confirm** touches no component; only the stamp is written
  (``accepted_as_is: true``). It is refused once a human has edited the
  record (ROADMAP D-17): re-saving the same values through **edit**
  re-affirms an edited verdict instead.
- **edit** rewrites one or more of ``EDITABLE`` (all eleven CPE attributes,
  §10.2) through ``cpeops.resolve.set_component`` (the frozen §11.11.2
  history push), validates the resulting whole via
  ``cpegen.review_web.bind_components`` before writing anything, re-binds
  ``record.cpe`` and refuses an unbindable result (I-1 applies to humans
  too); on a RESOLVED record it first reopens (``RESOLVED -> PENDING``,
  reason ``reopen_verdict_edited``) and the verdict lands on the reopened
  PENDING record. It may also carry **alternatives** (§10.2, D-20): deferred
  human triples kept alongside the primary answer, each bound and validated
  on its own (I-1), capped at five per record.
- **not_software** is the existing ``NOT_APPLICABLE`` terminal verdict,
  stamped like the others.

A **generated-proposal verdict** (F10.6, §10.2) is a plain guarded
transition, no stamp: **validate** (CANDIDATE -> VALIDATED) promotes
``record.proposal.cpe`` to ``record.cpe`` — the CPE `ingest` will publish;
**reject** (CANDIDATE -> REJECTED) records why a human declined the
proposal; **reopen** (NOT_APPLICABLE -> PENDING, F-13) withdraws a
``not_software`` verdict and, critically, **clears** ``record.assisted`` —
otherwise the row would still export as ``annotated`` with a verdict
nobody stands behind any more (§10.3).

``candidates[]`` is never touched by any verdict (§11.11.1): it is the
record of what the pipeline considered, and the input to the bias measure.
Neither is the **gold comparison set** (``export.BIAS_COMPONENTS`` /
``EDITABLE_GOLD``): it stays the four original attributes regardless of how
far ``EDITABLE`` grows, so F10.5's ``edit_rate`` stays comparable (§10.2).

Every component verdict may carry the annotator's **note** and **refs**
(ROADMAP D-19): free text and the URLs consulted, stored on the stamp
(``assisted.note`` / ``assisted.refs``). They are annotator context, not
component evidence — nothing in them is fetched or verified by code
(I-4/I-5 stay with ``evidence[]``) and neither resolution nor the bias
measure reads them; ``export --gold`` carries them into the archive.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from cpegen.review_web import CPE_ATTRS, bind_components
from cpegen.wfn import normalize_raw

from . import __version__
from .records import utc_now
from .resolve import bound_cpe, set_component
from .tracker import Tracker

EDITABLE = CPE_ATTRS  # (part, vendor, product, version, update, edition, language,
                       #  sw_edition, target_sw, target_hw, other) — grown from four
                       # to eleven at F10.6 (contract §10.2); the gold comparison
                       # set does NOT grow with it (see export.BIAS_COMPONENTS).
ALTERNATIVE_RELATIONS = ("component_identity", "host_platform", "vendor_variant", "renamed", "other")
ALTERNATIVES_MAX = 5
REJECT_REASONS = ("wrong_vendor", "wrong_product", "wrong_version", "wrong_part",
                  "duplicate", "not_software", "other")
NOTE_MAX_CHARS = 4000
REFS_MAX = 20


class VerdictError(ValueError):
    """A verdict cannot be applied as asked; nothing was written."""


def pipeline_version() -> str:
    return f"cpeops/{__version__}"


def normalize_note(note: "str | None") -> "str | None":
    """Strip; empty → ``None``; refuse anything longer than
    :data:`NOTE_MAX_CHARS` (the annotator writes context, not a document)."""
    if note is None:
        return None
    text = str(note).replace("\r\n", "\n").strip()
    if not text:
        return None
    if len(text) > NOTE_MAX_CHARS:
        raise VerdictError(f"note: longer than {NOTE_MAX_CHARS} characters")
    return text


def normalize_refs(refs: "list[str] | str | None") -> "list[str] | None":
    """One URL per item (a string is split on newlines); trimmed, blanks
    dropped, duplicates dropped keeping first occurrence; each must start
    with ``http://`` or ``https://`` (a reference is a link, not a note);
    at most :data:`REFS_MAX`; empty → ``None``."""
    if refs is None:
        return None
    items = refs.splitlines() if isinstance(refs, str) else list(refs)
    out: list[str] = []
    for item in items:
        url = str(item or "").strip()
        if not url:
            continue
        if not (url.startswith("http://") or url.startswith("https://")):
            raise VerdictError(f"refs: not an http(s) URL: {url!r}")
        if any(ch.isspace() for ch in url):
            raise VerdictError(f"refs: URL contains whitespace: {url!r}")
        if url not in out:
            out.append(url)
    if len(out) > REFS_MAX:
        raise VerdictError(f"refs: more than {REFS_MAX} URLs")
    return out or None


def stamp(record: dict[str, Any], *, accepted_as_is: bool, identity: str,
          now: datetime | None = None, note: "str | None" = None,
          refs: "list[str] | str | None" = None) -> None:
    """Overwrite ``record['assisted']``. Re-verdict is allowed (the last
    stamp wins, and every verdict is still its own ``history.jsonl`` line
    because the stamp is written before the (self-)transition that the
    ``assisted_stamp_ok`` guard checks) — except confirm over an edited
    record, which :func:`apply_confirm` refuses before stamping (D-17).
    ``note`` / ``refs`` (D-19) are normalized here and refused, before
    anything is written, when malformed."""
    record["assisted"] = {
        "pipeline_version": pipeline_version(),
        "accepted_as_is": bool(accepted_as_is),
        "identity": identity,
        "at": utc_now(now),
        "note": normalize_note(note),
        "refs": normalize_refs(refs),
    }


def apply_confirm(tracker: Tracker, record: dict[str, Any], *, identity: str,
                  now: datetime | None = None, note: "str | None" = None,
                  refs: "list[str] | str | None" = None) -> dict[str, Any]:
    """Confirm: no component is touched — provenance stays truthful.

    Refused on a record whose ``EDITABLE`` components already carry a
    ``human:*`` source (ROADMAP D-17, found live in S-5b): stamping
    ``accepted_as_is: true`` over an edited record would corrupt the
    accept-as-is rate D-15 measures. Re-saving the same values through
    :func:`apply_edit` re-affirms an edited verdict; nothing is written
    here."""
    edited = [name for name in EDITABLE
              if str((record.get(name) or {}).get("source") or "").startswith("human:")]
    if edited:
        raise VerdictError(
            "confirm: component(s) already edited by a human ({}) — confirming would "
            "stamp accepted_as_is=true over an edited record; use 'Save edit' "
            "(re-saving the same values re-affirms the edited verdict)".format(", ".join(edited)))
    state = record.get("state")
    stamp(record, accepted_as_is=True, identity=identity, now=now, note=note, refs=refs)
    reason = "verdict_confirmed"
    return tracker.transition(record, state, actor="human", identity=identity,
                              reason=reason, now=now)


def _normalize_component_edit(record: dict[str, Any], name: str, raw: "str | None") -> str:
    if raw is None or not str(raw).strip():
        raise VerdictError(f"edit: {name} is empty")
    text = str(raw).strip()
    value = text if text in ("*", "-") else normalize_raw(text)
    if name == "part":
        # bound_cpe() falls back silently to 'a' for anything outside
        # {a,o,h} (cpeops/resolve.py) — allowing '*'/'-' here would let an
        # edit claim a part value the bound CPE then quietly ignores.
        if value not in ("a", "o", "h"):
            raise VerdictError(f"edit: part must be one of a, o, h; got {raw!r}")
    if name == "version" and value not in ("*", "-") and \
            value.replace("_", " ") not in str(record.get("input") or "").lower():
        raise VerdictError(f"edit: version {raw!r} is not a verbatim substring of the input, and not '*'")
    return value


def _normalize_alternatives(record: dict[str, Any], alternatives: "list[dict] | None", *,
                            identity: str, now: datetime | None) -> list[dict[str, Any]]:
    """Validate a batch of proposed :data:`ALTERNATIVE_RELATIONS`-tagged
    triples before anything is written (§10.2, D-20): each one bound and
    validated on its own (I-1), version under I-3, refused if it duplicates
    the record's own primary triple, an existing alternative, or would push
    the list past :data:`ALTERNATIVES_MAX`."""
    if not alternatives:
        return []
    existing = record.get("alternatives") or []
    if len(existing) + len(alternatives) > ALTERNATIVES_MAX:
        raise VerdictError(
            f"alternatives: at most {ALTERNATIVES_MAX} entries per record "
            f"(already has {len(existing)}, {len(alternatives)} more given)")
    own = tuple((record.get(n) or {}).get("value") for n in ("part", "vendor", "product", "version"))
    seen_cpes = {a.get("cpe") for a in existing}
    out: list[dict[str, Any]] = []
    for i, item in enumerate(alternatives):
        if not isinstance(item, dict):
            raise VerdictError(f"alternatives[{i}]: must be an object")
        part = str(item.get("part") or "").strip()
        vendor_raw = str(item.get("vendor") or "").strip()
        product_raw = str(item.get("product") or "").strip()
        version_raw = str(item.get("version") or "").strip()
        relation = str(item.get("relation") or "").strip()
        reason = item.get("reason")
        if part not in ("a", "o", "h"):
            raise VerdictError(f"alternatives[{i}]: part must be one of a, o, h; got {item.get('part')!r}")
        if not vendor_raw or not product_raw or not version_raw:
            raise VerdictError(f"alternatives[{i}]: vendor, product and version are required")
        if relation not in ALTERNATIVE_RELATIONS:
            raise VerdictError(
                f"alternatives[{i}]: relation must be one of {ALTERNATIVE_RELATIONS}; got {item.get('relation')!r}")
        vendor = normalize_raw(vendor_raw)
        product = normalize_raw(product_raw)
        version = version_raw if version_raw == "*" else normalize_raw(version_raw)
        if version != "*" and version.replace("_", " ") not in str(record.get("input") or "").lower():
            raise VerdictError(
                f"alternatives[{i}]: version {version_raw!r} is not a verbatim substring of the input, and not '*'")
        bound = bind_components({"part": part, "vendor": vendor, "product": product, "version": version})
        if not bound["ok"]:
            raise VerdictError(f"alternatives[{i}]: does not bind to a valid CPE ({'; '.join(bound['errors'])})")
        cpe = bound["cpe"]
        triple = (part, vendor, product, version)
        if triple == own and all(v is not None for v in own):
            raise VerdictError(f"alternatives[{i}]: duplicates the record's own (part, vendor, product, version)")
        if cpe in seen_cpes:
            raise VerdictError(f"alternatives[{i}]: duplicates an existing alternative ({cpe})")
        seen_cpes.add(cpe)
        reason_text = str(reason).strip()[:600] if reason else None
        out.append({"cpe": cpe, "part": part, "vendor": vendor, "product": product, "version": version,
                    "relation": relation, "identity": identity, "at": utc_now(now),
                    "reason": reason_text or None})
    return out


def apply_edit(tracker: Tracker, record: dict[str, Any], edits: dict[str, "str | None"], *,
               identity: str, now: datetime | None = None, note: "str | None" = None,
               refs: "list[str] | str | None" = None,
               alternatives: "list[dict] | None" = None, reopen: bool = False) -> dict[str, Any]:
    """Edit: rewrite each ``edits`` component with ``human:<identity>`` at
    confidence 1.0, re-bind the CPE, refuse an unbindable result. A
    RESOLVED record is reopened first (``reopen_verdict_edited``) and the
    self-transition lands on the reopened PENDING record.

    ``reopen`` (F-41, S-12/F11.3): the explicit "Save edit & reopen ->
    PENDING" variant for UNRESOLVED/UNVERIFIED — unlike RESOLVED, reopening
    a still-open record is the human's *choice*, not automatic (a plain
    Save edit there stays a self-transition, same as before F-41), because
    it is only useful once the edit has actually settled the pair: the
    normal next step after fixing vendor/product is ``cpeops generate``,
    which only accepts PENDING (§11.13.1's "case A"). Same transition
    (``UNRESOLVED``/``UNVERIFIED`` -> ``PENDING``, reason
    ``reopen_verdict_edited``, already in ``states.yml``'s ``PENDING``
    reason vocabulary) as the RESOLVED path, no new engine code. May also
    append to ``record.alternatives`` (§10.2, D-20) — validated in full
    before any write, alongside the component edits, in the same verdict."""
    edits = edits or {}
    if not edits and not alternatives:
        raise VerdictError("edit: no components or alternatives given")
    unknown = set(edits) - set(EDITABLE)
    if unknown:
        raise VerdictError(f"edit: not editable: {sorted(unknown)} (editable: {EDITABLE})")
    normalized = {name: _normalize_component_edit(record, name, raw) for name, raw in edits.items()}
    # D-19: refuse malformed note/refs before any component is rewritten
    note = normalize_note(note)
    refs = normalize_refs(refs)
    # D-20: validate every alternative up front too — tot o res per verdict
    alt_entries = _normalize_alternatives(record, alternatives, identity=identity, now=now)

    state = record.get("state")
    if state == "RESOLVED" or (reopen and state in ("UNRESOLVED", "UNVERIFIED")):
        tracker.transition(record, "PENDING", actor="human", identity=identity,
                           reason="reopen_verdict_edited", ctx={"reopen": True}, now=now)
        state = "PENDING"
    for name, value in normalized.items():
        set_component(record, name, value, f"human:{identity}", 1.0, evidence=None, now=now)
    if normalized:
        record["cpe"] = bound_cpe(record)
        if not record["cpe"]:
            raise VerdictError("edit: the edited components do not bind to a valid CPE")
    if alt_entries:
        record["alternatives"] = (record.get("alternatives") or []) + alt_entries
    stamp(record, accepted_as_is=False, identity=identity, now=now, note=note, refs=refs)
    return tracker.transition(record, state, actor="human", identity=identity,
                              reason="verdict_edited", now=now)


def apply_not_software(tracker: Tracker, record: dict[str, Any], reason: str, *,
                       identity: str, now: datetime | None = None, note: "str | None" = None,
                       refs: "list[str] | str | None" = None) -> dict[str, Any]:
    """Not software: the existing ``NOT_APPLICABLE`` terminal verdict,
    stamped like the others (``accepted_as_is: false``)."""
    stamp(record, accepted_as_is=False, identity=identity, now=now, note=note, refs=refs)
    return tracker.transition(record, "NOT_APPLICABLE", actor="human", identity=identity,
                              reason=reason, now=now)


# ---------------------------------------------------- F10.6 (§10.2): generated-proposal verdicts


def apply_validate(tracker: Tracker, record: dict[str, Any], *, identity: str,
                   now: datetime | None = None) -> dict[str, Any]:
    """CANDIDATE -> VALIDATED (§10.2): a human accepts the generated
    proposal. Promotes ``record.proposal.cpe`` to ``record.cpe`` — the
    field ``ingest`` reads (records.py ``cpe_under_test`` already prefers
    the proposal for the guard itself; this makes the promotion permanent
    and visible on the record, not just for the one transition). No stamp:
    a generated-proposal verdict is a plain guarded transition, not a
    component annotation."""
    proposal = record.get("proposal") or {}
    cpe = proposal.get("cpe") or record.get("cpe")
    if not cpe:
        raise VerdictError("validate: record has no proposal to validate")
    record["cpe"] = cpe
    return tracker.transition(record, "VALIDATED", actor="human", identity=identity, now=now)


def apply_reject(tracker: Tracker, record: dict[str, Any], reason: str, *, identity: str,
                 now: datetime | None = None) -> dict[str, Any]:
    """CANDIDATE -> REJECTED (§10.2): a human declines the generated
    proposal. ``reason`` is the closed vocabulary of ``states.yml``'s
    ``REJECTED`` reasons (:data:`REJECT_REASONS`)."""
    reason = (reason or "").strip()
    if not reason:
        raise VerdictError("reject: reason is required")
    return tracker.transition(record, "REJECTED", actor="human", identity=identity,
                              reason=reason, now=now)


REOPENABLE_STATES = ("NOT_APPLICABLE", "UNRESOLVED", "UNVERIFIED")


def apply_reopen(tracker: Tracker, record: dict[str, Any], *, identity: str,
                 reason: str = "reopen_manual", now: datetime | None = None) -> dict[str, Any]:
    """-> PENDING, from NOT_APPLICABLE (F-13, §10.3), UNRESOLVED or
    UNVERIFIED (F-41, S-12/F11.3) — three transitions ``states.yml`` already
    had (``actor: human``, ``reopen_manual`` in ``PENDING``'s reason
    vocabulary); this function is the one place that decides when clearing
    the ``assisted`` stamp is part of "reopen".

    NOT_APPLICABLE: withdraws a ``not_software`` verdict, and the stamp
    **is** cleared — ``export --gold`` derives ``verdict = "not_software"``
    from the state and everything else from ``record.assisted``, so a
    reopen that left the stamp in place would export the row as
    ``annotated`` with whatever CPE the pipeline had left there, even
    though the annotator withdrew their verdict and has not (yet) replaced
    it. The withdrawn verdict is not lost — it is a line in
    ``history.jsonl`` (I-12); a fresh verdict writes a fresh stamp.

    UNRESOLVED/UNVERIFIED: a plain "put this back in the pipeline" — there
    is no not_software verdict to withdraw, so the stamp (if any, from an
    earlier Confirm/Save edit) is left as-is; F-41's other new button,
    "Save edit & reopen", is what pairs an edit with this transition when
    the two belong together."""
    state = record.get("state")
    if state not in REOPENABLE_STATES:
        raise VerdictError(f"reopen: record is {state}, not one of {REOPENABLE_STATES}")
    if state == "NOT_APPLICABLE":
        record["assisted"] = None
    return tracker.transition(record, "PENDING", actor="human", identity=identity,
                              reason=reason, now=now)


__all__ = ["ALTERNATIVE_RELATIONS", "ALTERNATIVES_MAX", "EDITABLE", "NOTE_MAX_CHARS", "REFS_MAX",
           "REJECT_REASONS", "VerdictError", "apply_confirm", "apply_edit", "apply_not_software",
           "apply_reject", "apply_reopen", "apply_validate", "normalize_note", "normalize_refs",
           "pipeline_version", "stamp"]
