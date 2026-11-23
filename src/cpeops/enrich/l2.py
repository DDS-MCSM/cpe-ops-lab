"""L2 enrichment — one missing component per model call (ARCHITECTURE.md §4.4).

Domain: ask a model one narrow question at a time — "given this input,
these fixed components and these page excerpts, what is the vendor?" —
and treat the answer as a *proposal with quoted evidence*. The code, not
the model, decides whether the evidence is verbatim, caps the confidence
and moves the record.

Implementation, per record (``enrich_record``):

1. **Askable** components in the order ``vendor → product → part``
   (:func:`askable_components`, §11.13.1): a component with no value, an
   L1 ``search-heuristic`` hint, or an ``agent-*`` proposal below
   ``candidate_min``. ``version`` is never asked: it comes only from the
   input (§9).
2. One **job** per (record, component): ``trigger.kind = human`` with the
   identity from the CLI (``batch`` + ``batch_id`` from the batch runner);
   steps ``reading aliases`` → ``fetching i/n`` →
   ``asking <provider>/<model>`` → ``validating`` → ``saving record``.
   The budget guard runs when the job starts and before every attempt.
3. Prompt = ``modes/_shared.md`` + ``batch/enrich-prompt.md`` (system) +
   a data block (user): ``component``, ``input``, ``input_id``,
   ``fixed_components`` as constraints (dictionary / rule / human sources
   only), ``candidates`` marked *may be wrong* (the askable components'
   own values, record.candidates[] from L0, alias hints, earlier values),
   and the sources as ``<<<SOURCE url=… status=ok|unavailable>>> …
   <<<END>>>``. The URLs come from the caller or, when it passes none,
   from what L1 found (:meth:`L2Runner.urls_from_l1`, §4.3). With no URL
   the input itself is the only source (``input:<input_id>``); evidence
   quoted from it is admissible but never *verified*.
4. The answer is schema-validated by the provider; the code then checks
   every evidence snippet against the cached fetch text of its URL and sets
   ``evidence.verified``. Accepted = non-null value, admissible value for
   the component, ≥ 1 evidence item.
5. ``confidence = min(model, l2.confidence_cap) × (1.0 if verified else
   0.5)``, and ≤ ``l2.unverified_cap`` when unverified — so an unverified
   component can only take the record to UNVERIFIED, never further.
6. Retries on transport error, non-JSON, schema failure or inadmissible
   value: ``task.retries`` extra attempts (backoff 1 s, 2 s, injectable).
   Exhausted → the record goes UNRESOLVED ``l2_failed:<component>``.
7. Every attempt is stamped into ``record.enrichment.l2[]`` with
   ``source = agent-L2:<provider>/<model>``, ``prompt_sha1``, ``usage``,
   ``attempts`` and the ``job`` id; the accepted value replaces the
   component (the previous value goes to ``component.history[]``).

State changes go through :class:`cpeops.tracker.Tracker` (never by hand):
an UNRESOLVED **or UNVERIFIED** record is reopened (→ PENDING,
``reopen_new_evidence``; the UNVERIFIED path is decision §11.13.2 of
session 4a) before the pass; after the pass PENDING → UNVERIFIED
(``evidence_unverified``) when any written component lacks verified
evidence, PENDING → UNRESOLVED (``l2_failed:<c>`` / ``no_candidate``)
when nothing could be written, and PENDING stays PENDING when every
written component is verified — "resolve again" (§4.5) is the L0 pass
:mod:`cpeops.resolve` runs over the enriched triple afterwards (the CLI
and the batch runner chain it; ``--no-resolve`` skips it).

A ``null`` answer writes nothing (rule §5): the attempt is recorded with
``error = "null: <justification>"`` and the component is left untouched.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable

from cpegen.wfn import bind_component

from .. import yamlish
from ..config import Paths, Thresholds
from ..fetch import clip_to_tokens, contains_verbatim, readable
from ..jobs import BudgetExceeded, Job, JobStore
from ..providers import Provider, ProviderError, ProviderReply, ReplayCapture, prompt_sha1
from ..records import RecordStore, utc_now
from ..search.base import order_urls, read_search_cache, search_record_errors
from ..states import ENRICHABLE_STATES
from ..tracker import Tracker, TransitionRefused

L2_ORDER = ("vendor", "product", "part")
# Sources that *constrain* the question (§11.13.1). Everything else —
# search heuristics and model proposals — is a candidate hint.
CONSTRAINT_SOURCES = ("dict:", "alias", "rule:", "regex:", "human:")
PART_VALUES = ("a", "o", "h")
DEFAULT_CAP = 0.85
DEFAULT_UNVERIFIED_CAP = 0.40
DEFAULT_BACKOFF = (1.0, 2.0)
INPUT_URL_PREFIX = "input:"


@dataclass
class Source:
    url: str
    text: str            # what the prompt shows (clipped)
    full_text: str       # what evidence is verified against (cached)
    status: str          # ok | unavailable
    fetched_at: str | None = None

    @property
    def readable(self) -> bool:
        return self.status == "ok" and bool(self.text.strip())


@dataclass
class L2Outcome:
    component: str
    status: str                      # accepted | unverified | null | failed | cancelled
    job_id: str | None
    value: str | None = None
    confidence: float | None = None
    attempts: int = 0
    error: str | None = None
    verified: bool = False


@dataclass
class L2Config:
    task_name: str = "enrich-l2"
    retries: int = 2
    cap: float = DEFAULT_CAP
    unverified_cap: float = DEFAULT_UNVERIFIED_CAP
    prompt_max_tokens: int = 3000
    max_urls: int = 3
    backoff: tuple[float, ...] = DEFAULT_BACKOFF

    @classmethod
    def from_settings(cls, thresholds: Thresholds | None, retries: int,
                      prompt_max_tokens: int = 3000, max_urls: int = 3) -> "L2Config":
        l2 = thresholds.section("l2") if thresholds else {}
        return cls(retries=max(0, min(int(retries), 2)),   # schema: attempts <= 3
                   cap=float(l2.get("confidence_cap", DEFAULT_CAP)),
                   unverified_cap=float(l2.get("unverified_cap", DEFAULT_UNVERIFIED_CAP)),
                   prompt_max_tokens=prompt_max_tokens, max_urls=max_urls)


# ---------------------------------------------------------------- prompt

def load_system_prompt(paths: Paths) -> str:
    """``modes/_shared.md`` + ``batch/enrich-prompt.md``, verbatim."""
    parts = []
    for p in (paths.shared_rules_md, paths.enrich_prompt_md):
        if not p.is_file():
            raise FileNotFoundError(f"prompt file missing: {p}")
        parts.append(p.read_text(encoding="utf-8").strip())
    return "\n\n---\n\n".join(parts) + "\n"


def answer_schema(record_schema: dict[str, Any]) -> dict[str, Any]:
    """``$defs/llm_component_answer`` as a standalone schema (its
    ``$ref`` to ``evidence`` resolved locally)."""
    defs = record_schema["$defs"]
    out = dict(defs["llm_component_answer"])
    out["$defs"] = {"evidence": defs["evidence"]}
    return out


def missing_components(record: dict[str, Any]) -> list[str]:
    """Components nobody has determined a value for, in order. Kept as the
    narrow "is there a hole" question (``cpeops export``, reports);
    :func:`askable_components` is what the runner asks."""
    out = []
    for name in L2_ORDER:
        comp = record.get(name) or {}
        if comp.get("value") is None:
            out.append(name)
    return out


def askable_components(record: dict[str, Any], thresholds: Any = None) -> list[str]:
    """Components L2 may be asked for, in order (decision 2026-08-24,
    session 4a, ARCHITECTURE.md §11.13.1).

    A component is **askable** when

    1. its ``value`` is null (nobody determined it), or
    2. its source is ``search-heuristic`` — an L1 hint is a hint, never an
       answer (§4.3: capped at 0.50, "cannot resolve on its own"), or
    3. it is an ``agent-*`` proposal below ``thresholds[component].candidate_min``
       — a below-threshold model value (a reader pre-fill at the
       unverified cap, an earlier unverified L2 answer) is a candidate,
       not a constraint.

    Anything else — ``dict:*``, ``alias``, ``rule:*``, ``regex:title``,
    ``human:*``, or an ``agent-*`` value at or above ``candidate_min`` — is
    left alone: asking again would spend tokens re-deriving what the
    dictionary or a human already said.

    Without ``thresholds`` only rules 1 and 2 apply (rule 3 needs the
    per-component floor)."""
    out = []
    for name in L2_ORDER:
        comp = record.get(name) or {}
        if comp.get("value") is None:
            out.append(name)
            continue
        source = str(comp.get("source") or "")
        if source.startswith("search-heuristic"):
            out.append(name)
            continue
        if source.startswith("agent-") and thresholds is not None:
            try:
                floor = float(thresholds.candidate_min(name))
            except (AttributeError, KeyError, TypeError, ValueError):
                continue
            if float(comp.get("confidence") or 0.0) < floor:
                out.append(name)
    return out


def source_kind(source: str | None) -> str:
    """Provider-independent label of a component source for the prompt
    (so the same prompt text replays identically whoever answered)."""
    src = source or ""
    if src.startswith(("dict:", "alias", "rule:", "regex:")):
        return "dictionary-backed"
    if src.startswith("agent-"):
        return "earlier model answer with evidence"
    if src.startswith("search-heuristic"):
        return "search heuristic"
    if src.startswith("human:"):
        return "human verdict"
    return "unknown source"


def fixed_components(record: dict[str, Any]) -> dict[str, str]:
    """The components shown to the model as **constraints** (decision
    2026-08-24, session 4a, §11.13.1).

    Only dictionary-backed, rule-derived and human sources constrain:
    ``dict:*``, ``alias``, ``rule:*``, ``regex:*``, ``human:*``. A
    ``search-heuristic`` or ``agent-*`` value is a *candidate* and appears
    under ``candidates:`` instead (:func:`candidate_hints`) — putting it
    here would be the anchoring failure §4.3 and §9 forbid.

    ``version`` is the exception and is always a constraint when it has a
    value: it is never asked (§9, version comes only from the input), so
    it can only ever be context — including a version a reader extracted
    from the input text."""
    out = {}
    for name in ("part", "vendor", "product", "version"):
        comp = record.get(name) or {}
        if comp.get("value") is None:
            continue
        source = str(comp.get("source") or "")
        if name == "version":
            out[name] = f"{comp['value']} (from input)"
            continue
        if not source.startswith(CONSTRAINT_SOURCES):
            continue
        out[name] = f"{comp['value']} ({source_kind(source)})"
    return out


def alias_hints(paths: Paths, record: dict[str, Any]) -> dict[str, list[str]]:
    """Vendor aliases from ``data/aliases.yml`` whose alias text appears in
    the input, as *candidate* hints (the file is human-validated, but L0 —
    not L2 — is where an alias resolves; here it is only a hint)."""
    path = paths.aliases_yml
    hints: dict[str, list[str]] = {}
    if not path.is_file():
        return hints
    try:
        data = yamlish.load(path)
    except Exception:
        return hints
    if not isinstance(data, dict):
        return hints
    text = (record.get("input") or "").lower()
    for entry in data.get("vendors") or []:
        if not isinstance(entry, dict):
            continue
        alias, vendor = str(entry.get("alias") or "").lower(), entry.get("vendor")
        if alias and vendor and alias in text:
            hints.setdefault("vendor", []).append(f"{vendor} (alias of '{alias}', may be wrong)")
    normalized = record.get("normalized") or ""
    for entry in data.get("titles") or []:
        if not isinstance(entry, dict):
            continue
        alias = str(entry.get("alias") or "")
        if alias and alias.replace(" ", "") == normalized:
            for key in ("vendor", "product", "part"):
                if entry.get(key):
                    hints.setdefault(key, []).append(f"{entry[key]} (title alias, may be wrong)")
    return hints


def proposed_components(record: dict[str, Any]) -> dict[str, str]:
    """Current component values that are **proposals, not constraints**
    (§11.13.1): a ``search-heuristic`` hint or an ``agent-*`` answer.
    They go under ``candidates:`` in the prompt — never under
    ``fixed_components`` — so the anchoring guard (§9) applies to every
    value the pipeline itself produced, whatever its confidence."""
    out = {}
    for name in L2_ORDER:
        comp = record.get(name) or {}
        source = str(comp.get("source") or "")
        if comp.get("value") is None or not source or source.startswith(CONSTRAINT_SOURCES):
            continue
        out[name] = str(comp["value"])
    return out


def candidate_hints(record: dict[str, Any], aliases: dict[str, list[str]]) -> dict[str, list[str]]:
    """Everything labelled *candidate* in the prompt: the current value of
    every component the pipeline proposed (:func:`proposed_components` —
    an L1 search heuristic, a reader pre-fill, an earlier model answer),
    the L0 candidates (rubric F), alias hints, and earlier values of the
    components (history).

    Labels are provider-independent (:func:`source_kind`) so the same
    prompt — and its ``prompt_sha1`` — replays identically whoever
    answered (§11.10.5)."""
    hints: dict[str, list[str]] = {k: list(v) for k, v in aliases.items()}
    for name, value in proposed_components(record).items():
        comp = record.get(name) or {}
        label = f"{value} ({source_kind(comp.get('source'))}, may be wrong)"
        current = hints.setdefault(name, [])
        if label not in current:
            current.insert(0, label)
    for cand in record.get("candidates") or []:
        for key in ("vendor", "product", "part"):
            value = cand.get(key)
            if value:
                label = f"{value} (index candidate, score {cand.get('score', 0):.2f}, may be wrong)"
                if label not in hints.setdefault(key, []):
                    hints[key].append(label)
    for key in L2_ORDER:
        for h in (record.get(key) or {}).get("history") or []:
            if h.get("value"):
                hints.setdefault(key, []).append(f"{h['value']} (earlier value, {source_kind(h.get('source'))}, may be wrong)")
    return hints


def build_user_prompt(record: dict[str, Any], component: str, sources: list[Source],
                      hints: dict[str, list[str]]) -> str:
    lines = [f"component: {component}",
             f"input: {json.dumps(record.get('input') or '', ensure_ascii=False)}",
             f"input_id: {record['input_id']}",
             f"input_kind: {record.get('input_kind') or 'title'}"]
    fixed = fixed_components(record)
    lines.append("fixed_components:" + ("" if fixed else " (none)"))
    for k, v in fixed.items():
        lines.append(f"  {k}: {v}")
    lines.append("candidates:" + ("" if hints else " (none)"))
    for k, values in hints.items():
        for v in values:
            lines.append(f"  {k}: {v}")
    lines.append("sources:")
    for s in sources:
        status = "ok" if s.readable else "unavailable"
        lines.append(f"<<<SOURCE url={s.url} status={status}>>>")
        if s.readable:
            lines.append(s.text)
        lines.append("<<<END>>>")
    lines.append("")
    lines.append(f'Answer with one JSON object for component "{component}".')
    return "\n".join(lines) + "\n"


def prepare_sources(record: dict[str, Any], fetched: list[dict[str, Any]],
                    *, max_tokens: int) -> list[Source]:
    """Readable fetch records become sources sharing ``max_tokens``;
    unreadable ones stay listed as unavailable (their URL is known, their
    text is not). With no readable page, the input text is the only source."""
    readable_records = [f for f in fetched if readable(f)]
    share = max(1, max_tokens // max(1, len(readable_records))) if readable_records else max_tokens
    out: list[Source] = []
    for f in fetched:
        if readable(f):
            text, _ = clip_to_tokens(f["text"], share)
            out.append(Source(f["url"], text, f["text"], "ok", f.get("fetched_at")))
        else:
            out.append(Source(f["url"], "", "", "unavailable", f.get("fetched_at")))
    if not readable_records:
        text = record.get("input") or ""
        out.append(Source(f"{INPUT_URL_PREFIX}{record['input_id']}", text, text, "ok", None))
    return out


# ----------------------------------------------------------- validation

def admissible_value(component: str, value: str) -> str | None:
    """Why ``value`` cannot be written for ``component`` (None = fine)."""
    if component == "part":
        return None if value in PART_VALUES else f"part must be one of {PART_VALUES}"
    if not value or value != value.strip().lower():
        return "value must be lowercase and trimmed"
    try:
        bind_component(value)
    except (TypeError, ValueError) as exc:
        return f"value does not bind: {exc}"
    if value in ("*", "-"):
        return "logical values are not answers"
    return None


def verify_evidence(answer: dict[str, Any], sources: list[Source],
                    now: datetime | None = None) -> tuple[list[dict[str, Any]], bool]:
    """Stamp ``verified`` on every evidence item by code: true iff the URL is
    a fetched source and the snippet is a verbatim substring of its cached
    text — verbatim modulo typography (:func:`cpeops.fetch.fold_typography`,
    decision 2026-08-24: curly quotes, dashes and NBSP are folded on both
    sides; case is not). Quotes from the input pseudo-source are kept but
    never verified."""
    by_url = {s.url: s for s in sources}
    stamp = utc_now(now)
    out = []
    any_verified = False
    for item in answer.get("evidence") or []:
        url = str(item.get("url") or "")
        snippet = str(item.get("snippet") or "")
        src = by_url.get(url)
        verified = False
        if src is not None and src.readable and not url.startswith(INPUT_URL_PREFIX):
            verified = contains_verbatim(snippet, src.full_text)
        any_verified = any_verified or verified
        out.append({"url": url, "snippet": snippet,
                    "fetched_at": (src.fetched_at if src and src.fetched_at else stamp),
                    "verified": verified})
    return out, any_verified


def l2_confidence(model_confidence: float, verified: bool, cfg: L2Config) -> float:
    conf = min(float(model_confidence), cfg.cap) * (1.0 if verified else 0.5)
    if not verified:
        conf = min(conf, cfg.unverified_cap)
    return round(max(0.0, min(1.0, conf)), 2)


# ---------------------------------------------------------------- runner

@dataclass
class L2Runner:
    """Everything ``enrich_record`` needs, built once per CLI run."""

    paths: Paths
    store: RecordStore
    tracker: Tracker
    jobs: JobStore
    provider: Provider
    fetcher: Any                                  # Fetcher | ReplayFetcher (duck-typed .fetch)
    config: L2Config = field(default_factory=L2Config)
    identity: str = ""
    thresholds: Thresholds | None = None            # candidate_min per component (askable rule)
    search_cache: Any = None                        # duck-typed .get(input_id) -> §6.3 record
    aggregators: frozenset[str] = frozenset()       # config/aggregators.txt (URL ordering)
    allow_aggregator_urls: bool = True              # fetch.allow_non_vendor_domains
    capture: ReplayCapture | None = None
    trigger: dict[str, Any] | None = None         # job trigger; default human + identity
    resolve_again: Callable[[dict[str, Any]], Any] | None = None   # §4.5 tail: L0 over the enriched triple
    last_resolve_again: Any = None
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], datetime] | None = None
    system_prompt: str | None = None
    schema: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.system_prompt is None:
            self.system_prompt = load_system_prompt(self.paths)
        if self.schema is None:
            self.schema = answer_schema(self.store.schema)
        if self.trigger is None:
            self.trigger = {"kind": "human", "identity": self.identity}
        if self.trigger.get("kind") == "human" and not (self.trigger.get("identity") or "").strip():
            raise ValueError("L2 needs an identity (trigger.kind = human)")

    def _now(self) -> datetime | None:
        return self.clock() if self.clock else None

    # ------------------------------------------------------------------

    def urls_from_l1(self, record: dict[str, Any]) -> list[str]:
        """The URLs L1 found for this record (§4.3): read the cached search
        record named by ``record.enrichment.l1`` and order it
        non-aggregator first, vendor-domain first, up to ``max_urls``.

        Only a ``status: ok`` L1 run has URLs. An unreadable or absent
        cache yields none — L2 then runs with the input alone (§11.10.4),
        never with a fabricated URL."""
        l1 = ((record.get("enrichment") or {}).get("l1")) or {}
        if l1.get("status") != "ok":
            return []
        cached: dict[str, Any] | None = None
        if self.search_cache is not None:
            try:
                cached = self.search_cache.get(record["input_id"])
            except Exception:                        # a broken cache is not an L2 failure
                cached = None
        if cached is None and l1.get("cache"):
            cached = read_search_cache(self.paths.under_data(str(l1["cache"])))
        if not cached or search_record_errors(cached):
            return []
        vendor = (record.get("vendor") or {}).get("value")
        return order_urls(cached.get("results") or [], vendor=vendor,
                          aggregators=self.aggregators, limit=self.config.max_urls,
                          allow_aggregators=self.allow_aggregator_urls)

    def enrich_record(self, record: dict[str, Any], urls: list[str] | None = None) -> list[L2Outcome]:
        """Run L2 over every **askable** component of ``record`` (already
        loaded from the store). Returns one outcome per component asked.

        ``urls`` omitted (``None``) means "use what L1 found"
        (:meth:`urls_from_l1`); an explicit list — including ``[]`` — is
        used as given, so a caller can force the input-only path."""
        urls = list(self.urls_from_l1(record) if urls is None else urls)[: self.config.max_urls]
        askable = askable_components(record, self.thresholds)
        if not askable:
            return []
        if record.get("state") in ("UNRESOLVED", "UNVERIFIED"):
            self.tracker.transition(record, "PENDING", actor="pipeline",
                                    reason="reopen_new_evidence", ctx={"reopen": True}, now=self._now())
        if record.get("state") != "PENDING":
            raise TransitionRefused(
                f"{record['input_id']}: L2 runs on {'/'.join(ENRICHABLE_STATES)} records, "
                f"not {record.get('state')}")
        outcomes: list[L2Outcome] = []
        for component in askable:
            outcome = self._enrich_component(record, component, urls)
            outcomes.append(outcome)
            if outcome.status == "cancelled":
                break                                   # budget: nothing further is called
        # Resolve again (§4.5) BEFORE settling: when the dictionary accepts
        # the enriched pair, the sources become dict:* and the record is
        # RESOLVED (or UNRESOLVED ambiguous) regardless of whether the
        # model's evidence was verified — the dictionary is the evidence.
        # Only when L0 does not accept does the L2 settlement apply.
        self.last_resolve_again = None
        written = [o for o in outcomes if o.status in ("accepted", "unverified")]
        if (self.resolve_again is not None and written and record.get("state") == "PENDING"
                and all((record.get(k) or {}).get("value") for k in ("vendor", "product"))):
            self.last_resolve_again = self.resolve_again(record)
            if record.get("state") != "PENDING":
                return outcomes
        self._settle_state(record, outcomes)
        return outcomes

    # ------------------------------------------------------------------

    def _enrich_component(self, record: dict[str, Any], component: str,
                          urls: list[str]) -> L2Outcome:
        job = self.jobs.create(record, "l2", component, trigger=dict(self.trigger or {}),
                               now=self._now())
        try:
            job.start(now=self._now())
        except BudgetExceeded as exc:
            return L2Outcome(component, "cancelled", job.id, error=str(exc))

        job.step("reading aliases", now=self._now())
        hints = candidate_hints(record, alias_hints(self.paths, record))

        fetched: list[dict[str, Any]] = []
        for i, url in enumerate(urls, 1):
            job.step(f"fetching {i}/{len(urls)}", i / len(urls), now=self._now())
            rec = self.fetcher.fetch(url)
            fetched.append(rec)
            if self.capture is not None and rec.get("status") is not None and "error" not in rec:
                self.capture.add_fetch(rec)
        sources = prepare_sources(record, fetched, max_tokens=self.config.prompt_max_tokens)
        user = build_user_prompt(record, component, sources, hints)
        sha1 = prompt_sha1(self.system_prompt, user)
        key = (record["input_id"], component)

        attempts = 0
        last_error: str | None = None
        reply: ProviderReply | None = None
        answer: dict[str, Any] | None = None
        while attempts < 1 + self.config.retries:
            if attempts:
                job.step(f"retrying after error (attempt {attempts + 1})", now=self._now())
                delay = self.config.backoff[min(attempts - 1, len(self.config.backoff) - 1)]
                self.sleep(delay)
                try:
                    job.assert_within_budget(now=self._now())
                except BudgetExceeded as exc:
                    self._stamp_entry(record, component, job, reply, attempts, str(exc))
                    return L2Outcome(component, "cancelled", job.id, attempts=attempts, error=str(exc))
            attempts += 1
            try:
                reply = self.provider.complete_json(self.system_prompt, user, self.schema,
                                                    job=job, key=key)
            except ProviderError as exc:
                last_error = f"transport: {exc}"
                continue
            if self.capture is not None:
                self.capture.add_answer(key, reply)
            if not reply.ok:
                last_error = reply.error
                continue
            job.step("validating", now=self._now())
            candidate = reply.json or {}
            if candidate.get("component") != component:
                last_error = f"schema: answered for {candidate.get('component')!r}, asked {component!r}"
                continue
            value = candidate.get("value")
            if value is not None:
                why = admissible_value(component, str(value))
                if why:
                    last_error = f"inadmissible: {why}"
                    continue
            answer = candidate
            break

        if answer is None:
            error = f"l2_failed:{component} ({last_error})"
            self._stamp_entry(record, component, job, reply, attempts, error, sha1)
            job.close("failed", error=error, now=self._now())
            return L2Outcome(component, "failed", job.id, attempts=attempts, error=error)

        if answer.get("value") is None:
            justification = answer.get("justification") or "no supporting source"
            error = f"null: {justification}"[:600]
            self._stamp_entry(record, component, job, reply, attempts, error, sha1)
            job.close("done", now=self._now())
            return L2Outcome(component, "null", job.id, attempts=attempts, error=error)

        evidence, verified = verify_evidence(answer, sources, self._now())
        confidence = l2_confidence(answer.get("confidence", 0.0), verified, self.config)
        self._write_component(record, component, str(answer["value"]), confidence, evidence,
                              reply, answer)
        self._stamp_entry(record, component, job, reply, attempts, None, sha1)
        job.step("saving record", now=self._now())
        self.store.save(record, now=self._now())
        job.close("done", now=self._now())
        return L2Outcome(component, "accepted" if verified else "unverified", job.id,
                         value=str(answer["value"]), confidence=confidence, attempts=attempts,
                         verified=verified)

    # ------------------------------------------------------------------

    def _write_component(self, record: dict[str, Any], component: str, value: str,
                         confidence: float, evidence: list[dict[str, Any]],
                         reply: ProviderReply, answer: dict[str, Any]) -> None:
        comp = record.setdefault(component, {"value": None, "source": None, "confidence": 0.0, "evidence": None})
        if comp.get("value") is not None or comp.get("source"):
            comp.setdefault("history", []).append({
                "value": comp.get("value"), "source": comp.get("source"),
                "confidence": float(comp.get("confidence") or 0.0),
                "evidence": comp.get("evidence"), "at": utc_now(self._now())})
        note_parts = []
        if answer.get("corrects_candidate"):
            note_parts.append("corrects candidate")
        if answer.get("justification"):
            note_parts.append(str(answer["justification"]))
        if not any(e.get("verified") for e in evidence):
            note_parts.append(f"evidence unverified: confidence capped at {self.config.unverified_cap:.2f}")
        comp["value"] = value
        comp["source"] = f"agent-L2:{reply.source}"
        comp["confidence"] = confidence
        comp["evidence"] = evidence
        comp["note"] = "; ".join(note_parts)[:600] or None

    def _stamp_entry(self, record: dict[str, Any], component: str, job: Job,
                     reply: ProviderReply | None, attempts: int, error: str | None,
                     sha1: str | None = None) -> None:
        entry: dict[str, Any] = {
            "component": component,
            "source": f"agent-L2:{reply.source if reply else self.provider.source}",
            "usage": {"in": int(job.usage.get("in") or 0), "out": int(job.usage.get("out") or 0),
                      "reasoning": int(job.usage.get("reasoning") or 0)},
            "attempts": max(1, min(3, attempts)),
            "error": error,
            "job": job.id,
        }
        if sha1:
            entry["prompt_sha1"] = sha1
        enrichment = record.setdefault("enrichment", {})
        enrichment.setdefault("l2", []).append(entry)
        # persist the attempt even when nothing else changed (failed / null / cancelled)
        self.store.save(record, now=self._now())

    def _settle_state(self, record: dict[str, Any], outcomes: list[L2Outcome]) -> None:
        if not outcomes or record.get("state") != "PENDING":
            return
        written = [o for o in outcomes if o.status in ("accepted", "unverified")]
        unverified = [o for o in written if o.status == "unverified"]
        failed = [o for o in outcomes if o.status == "failed"]
        nulls = [o for o in outcomes if o.status == "null"]
        cancelled = [o for o in outcomes if o.status == "cancelled"]
        if unverified:
            self.tracker.transition(record, "UNVERIFIED", actor="pipeline",
                                    reason="evidence_unverified", now=self._now())
        elif failed and not written:
            self.tracker.transition(record, "UNRESOLVED", actor="pipeline",
                                    reason=f"l2_failed:{failed[0].component}", now=self._now())
        elif nulls and not written and not cancelled:
            self.tracker.transition(record, "UNRESOLVED", actor="pipeline",
                                    reason="no_candidate", now=self._now())
        # written & all verified, or budget-cancelled before anything: stays PENDING
        # (next: resolve again, session 3; cancelled records wait for more budget)


def stale_check(jobs: JobStore, now: datetime | None = None) -> list[str]:
    """What the runner does at start: sweep stale running jobs."""
    return jobs.sweep_stale(now=now)
