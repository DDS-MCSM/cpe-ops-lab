"""L1 enrichment — cheap, model-free hints from the open web (ARCHITECTURE.md §4.3).

Domain. Before spending a model call, ask a search engine once: who makes
this and what is it called? The answer is never trusted on its own — the
hints are capped at ``l1.confidence_cap`` (0.50), they are shown to L2 as
*candidates that may be wrong* (§11.13.1) and they can never make a
record RESOLVED (§4.4). What L1 really buys is the **URLs**: the pages L2
reads to find verbatim evidence.

Implementation, per record (:meth:`L1Runner.enrich_record`):

1. One **job** per record (stage ``l1``, zero tokens — search calls are
   metered by the provider, not by the token ledger); steps
   ``searching`` → ``reading cache`` → ``writing hints`` → ``saving record``.
2. The query is built from the record (:func:`build_query`); the search
   goes through the cache first (``ttl_days``), then the provider, keyed
   by ``input_id`` so identical titles share the work (§3.3).
3. Heuristics over the results (§4.3), all deterministic:
   ``vendor candidate`` = registrable domain of the first non-aggregator
   result, mapped through the vendor alias table;
   ``product candidate`` = most frequent 2–4-gram across the result
   titles after removing vendor and version-like tokens;
   ``urls`` = up to ``fetch.max_urls`` non-aggregator URLs, vendor-domain
   first (:func:`cpeops.search.base.order_urls`).
4. Hints are written as components with ``source: "search-heuristic"``,
   ``confidence`` = the L1 cap, and the search result as evidence
   (``verified: false`` — a snippet is not a fetched page). They are
   written **only** where the component is askable (§11.13.1): L1 never
   overwrites a dictionary, rule or human value.
5. ``record.enrichment.l1 = {status, cache, provider}`` on every run.
   ``status`` is ``ok`` (results, hints written or not), ``empty`` (the
   provider answered with zero results), ``unavailable`` (the call
   failed) or ``skipped`` (nothing askable, or L1 is not wired).

**Hard rule (§4.3, §9).** If the search fails or returns zero results,
L1 writes *nothing* into the components and nothing into the cache —
only the status — and L2 runs with the input alone.

Session split (§12 row 4). Session 4a wrote the plumbing, the state
handling and the contract (the seam tests use ``StubL1``-style doubles for
the two heuristics). Session 4b filled :meth:`L1Runner.vendor_candidate`
and :meth:`L1Runner.product_candidate` against
``docs/session-4b-contract.md`` §"vendor candidate" / §"product candidate",
plus the on-disk cache (:mod:`cpeops.search.cache`) and the live search
clients (:mod:`cpeops.search.brave`, :mod:`cpeops.search.serpapi`).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Protocol, runtime_checkable

from cpegen.wfn import normalize_raw

from ..config import Paths, SearchConfig, Thresholds
from ..jobs import BudgetExceeded, JobStore
from ..records import RecordStore, utc_now
from ..search.base import (SearchError, SearchResult, domain_of, is_aggregator, order_urls,
                           registrable_domain, search_record_errors)
from ..states import ENRICHABLE_STATES
from ..tracker import Tracker, TransitionRefused
from .l2 import askable_components

L1_SOURCE = "search-heuristic"
L1_COMPONENTS = ("vendor", "product")          # part is never a search heuristic (§4.3)
DEFAULT_CONFIDENCE_CAP = 0.50
STATUSES = ("ok", "empty", "unavailable", "skipped")
# Tokens dropped from a product n-gram: they say "download this", not
# "this is what the product is called".
_VERSION_LIKE = re.compile(r"^v?\d+(?:[._-]\d+)*[a-z]?$", re.IGNORECASE)
# Title tokenization for the product heuristic (§4.3): lowercase, split on
# non-alphanumerics — the same rule for every result, aggregators included.
_TOKEN_RE = re.compile(r"[a-z0-9]+")


def is_version_like(token: str) -> bool:
    """A token that looks like a version and must not enter a product
    n-gram (``7.2``, ``v2``, ``2.10.28``, ``1.0.0b``)."""
    return bool(token) and bool(_VERSION_LIKE.match(token.strip()))


def build_query(record: dict[str, Any]) -> str:
    """The search query for a record: the raw input text (what the human
    wrote), trimmed and whitespace-collapsed. Deterministic, so the cache
    key and the query stay in step; the ``input_id`` is what the cache is
    keyed on (§3.3), never the query string."""
    return " ".join(str(record.get("input") or "").split())


@dataclass
class L1Outcome:
    """What one L1 pass did. ``status`` is the ``enrichment.l1.status``
    written to the record; ``vendor`` / ``product`` are the hints
    actually written (``None`` when nothing was)."""

    status: str
    vendor: str | None = None
    product: str | None = None
    urls: list[str] = field(default_factory=list)
    job_id: str | None = None
    cache: str | None = None
    provider: str | None = None
    error: str | None = None
    written: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status == "ok"


@runtime_checkable
class L1RunnerLike(Protocol):
    """What :mod:`cpeops.batch` needs from an L1 runner — the seam session
    4b implements and the tests fake."""

    def enrich_record(self, record: dict[str, Any]) -> L1Outcome: ...


@dataclass
class L1Config:
    """L1 knobs, resolved from ``search`` (§4.3), ``fetch.max_urls`` and
    ``thresholds.l1.confidence_cap``."""

    max_results: int = 10
    max_urls: int = 3
    ttl_days: int = 30
    confidence_cap: float = DEFAULT_CONFIDENCE_CAP
    allow_aggregator_urls: bool = True

    @classmethod
    def from_settings(cls, search: SearchConfig, thresholds: Thresholds | None = None,
                      max_urls: int = 3, allow_aggregator_urls: bool = True) -> "L1Config":
        l1 = thresholds.section("l1") if thresholds else {}
        return cls(max_results=int(search.max_results), max_urls=int(max_urls),
                   ttl_days=int(search.ttl_days),
                   confidence_cap=float(l1.get("confidence_cap", DEFAULT_CONFIDENCE_CAP)),
                   allow_aggregator_urls=bool(allow_aggregator_urls))


@dataclass
class L1Runner:
    """L1 as a stage: search once per record, write hints and URLs, never
    a state the pipeline has not earned.

    Constructor arguments are the contract session 4b must keep:
    ``L1Runner(paths, store, tracker, jobs, search, cache, config,
    trigger)`` with ``search`` any :class:`cpeops.search.base.SearchProvider`
    and ``cache`` any :class:`cpeops.search.base.SearchCache`."""

    paths: Paths
    store: RecordStore
    tracker: Tracker
    jobs: JobStore
    search: Any                                   # SearchProvider (duck-typed .search)
    cache: Any = None                             # SearchCache (duck-typed .get / .put)
    config: L1Config = field(default_factory=L1Config)
    trigger: dict[str, Any] | None = None
    thresholds: Thresholds | None = None
    aggregators: frozenset[str] = frozenset()
    aliases: Any = None                           # cpegen.dictionary.VendorAliases (session 4b)
    capture: Any = None                           # ReplayCapture (duck-typed .add_search)
    clock: Callable[[], datetime] | None = None

    def __post_init__(self) -> None:
        if self.trigger is None:
            self.trigger = {"kind": "human", "identity": ""}
        if self.trigger.get("kind") == "human" and not (self.trigger.get("identity") or "").strip():
            raise ValueError("L1 needs an identity (trigger.kind = human)")

    def _now(self) -> datetime | None:
        return self.clock() if self.clock else None

    # ------------------------------------------------------- heuristics

    def vendor_candidate(self, result: SearchResult) -> str | None:
        """§4.3: the registrable domain of the first result whose domain is
        not an aggregator, mapped through the vendor alias table
        (``schneider-electric.com`` → ``schneider-electric``). ``None``
        when no result qualifies.

        docs/session-4b-contract.md §"vendor candidate": walk the results
        in **rank order**, skip aggregators and hosts with no domain, take
        the first label of the registrable domain, map it through
        ``self.aliases`` (:meth:`cpegen.dictionary.VendorAliases.resolve`)
        when one is configured — the **first** entry of that list is the
        highest-CPE-volume spelling and is the one taken, never a "closest
        match" pick — and keep the raw domain label when the table knows
        nothing about it. Never returns an aggregator label."""
        for hit in sorted(result.results, key=lambda h: h.rank):
            if is_aggregator(hit.domain, self.aggregators):
                continue
            if not domain_of(hit.url):
                continue
            label = registrable_domain(hit.domain).split(".")[0]
            if not label:
                continue
            spellings: list[str] = []
            if self.aliases is not None:
                try:
                    spellings = list(self.aliases.resolve(label))
                except Exception:                  # a broken alias table is not a heuristic failure
                    spellings = []
            vendor = spellings[0] if spellings else label
            vendor = normalize_raw(vendor)
            return vendor or None
        return None

    def product_candidate(self, result: SearchResult, vendor: str | None) -> str | None:
        """§4.3: the most frequent 2–4-gram across the result titles after
        removing vendor tokens and version-like tokens
        (:func:`is_version_like`), joined with ``_``. ``None`` when no
        n-gram repeats.

        docs/session-4b-contract.md §"product candidate": tokenize every
        title (lowercase, split on non-alphanumerics), across **all**
        results including aggregators — a title is text, not vendor
        evidence. Drop tokens that are the vendor or part of it, tokens
        that look like a version and single-character tokens. Count
        contiguous n-grams of length 2, 3 and 4 across titles, falling
        back to single tokens only when no multi-token n-gram repeats.
        The winner is the most frequent n-gram; ties break on the longer
        n-gram first, then the earliest first occurrence — deterministic,
        because the record it writes is compared byte for byte in replay.
        Requires a count ≥ 2 (a single occurrence is not a pattern)."""
        vendor_tokens = set(_TOKEN_RE.findall((vendor or "").lower()))
        counts: dict[tuple[str, ...], int] = {}
        first_seen: dict[tuple[str, ...], tuple[int, int]] = {}

        def _see(ngram: tuple[str, ...], title_idx: int, pos: int) -> None:
            counts[ngram] = counts.get(ngram, 0) + 1
            seen_at = (title_idx, pos)
            if ngram not in first_seen or seen_at < first_seen[ngram]:
                first_seen[ngram] = seen_at

        for title_idx, hit in enumerate(result.results):
            tokens = [t for t in _TOKEN_RE.findall((hit.title or "").lower())
                     if t not in vendor_tokens and not is_version_like(t) and len(t) > 1]
            for n in (2, 3, 4):
                for pos in range(len(tokens) - n + 1):
                    _see(tuple(tokens[pos:pos + n]), title_idx, pos)
            for pos, token in enumerate(tokens):
                _see((token,), title_idx, pos)

        multi = {ngram: n for ngram, n in counts.items() if len(ngram) >= 2 and n >= 2}
        pool = multi or {ngram: n for ngram, n in counts.items() if len(ngram) == 1 and n >= 2}
        if not pool:
            return None
        winner = max(pool, key=lambda ngram: (pool[ngram], len(ngram),
                                              -first_seen[ngram][0], -first_seen[ngram][1]))
        value = normalize_raw("_".join(winner))
        return value or None

    def urls_for(self, result: SearchResult, vendor: str | None) -> list[str]:
        """§4.3: up to ``max_urls`` URLs, non-aggregator first and
        vendor-domain first within those. Decided and implemented in
        session 4a — :func:`cpeops.search.base.order_urls` — so L1 and L2
        order URLs by the same rule."""
        return order_urls(result.results, vendor=vendor, aggregators=self.aggregators,
                          limit=self.config.max_urls,
                          allow_aggregators=self.config.allow_aggregator_urls)

    # ------------------------------------------------------------ pass

    def enrich_record(self, record: dict[str, Any]) -> L1Outcome:
        """One L1 pass over ``record`` (already loaded from the store)."""
        askable = [c for c in askable_components(record, self.thresholds) if c in L1_COMPONENTS]
        if not askable:
            return self._finish(record, L1Outcome("skipped", error="nothing askable"))
        if record.get("state") not in ENRICHABLE_STATES:
            raise TransitionRefused(
                f"{record['input_id']}: L1 runs on {'/'.join(ENRICHABLE_STATES)} records, "
                f"not {record.get('state')}")

        job = self.jobs.create(record, "l1", None, trigger=dict(self.trigger or {}), now=self._now())
        try:
            job.start(now=self._now())
        except BudgetExceeded as exc:              # cannot happen for l1 (no tokens); kept for the record
            return self._finish(record, L1Outcome("skipped", error=str(exc), job_id=job.id))

        input_id = record["input_id"]
        query = build_query(record)
        cached = None
        if self.cache is not None:
            job.step("reading cache", now=self._now())
            try:
                cached = self.cache.get(input_id)
            except Exception:                      # a broken cache is a miss, never a failure
                cached = None
            if cached is not None and search_record_errors(cached):
                cached = None

        if cached is not None:
            result = SearchResult.from_record(cached)
        else:
            job.step("searching", now=self._now())
            try:
                result = self.search.search(query, key=input_id)
            except SearchError as exc:
                outcome = L1Outcome("unavailable", job_id=job.id, error=str(exc),
                                    provider=getattr(self.search, "name", None))
                self._finish(record, outcome)
                job.close("done", now=self._now())
                return outcome
            if not result.ok:
                outcome = L1Outcome("unavailable", job_id=job.id, error=result.error,
                                    provider=result.provider)
                self._finish(record, outcome)
                job.close("done", now=self._now())
                return outcome
            if result.empty:
                # Hard rule §4.3: zero results write nothing — not into the
                # components, not into the cache.
                outcome = L1Outcome("empty", job_id=job.id, provider=result.provider)
                self._finish(record, outcome)
                job.close("done", now=self._now())
                return outcome
            cache_record = result.to_record(self.config.ttl_days)
            if self.cache is not None:
                job.step("caching", now=self._now())
                self.cache.put(input_id, cache_record)
            if self.capture is not None:
                self.capture.add_search(input_id, cache_record)

        job.step("writing hints", now=self._now())
        vendor = self.vendor_candidate(result) if "vendor" in askable else None
        product = self.product_candidate(result, vendor) if "product" in askable else None
        urls = self.urls_for(result, vendor)
        outcome = L1Outcome("ok", vendor=vendor, product=product, urls=urls, job_id=job.id,
                            provider=result.provider)
        if (vendor or product) and record.get("state") in ("UNRESOLVED", "UNVERIFIED"):
            self.tracker.transition(record, "PENDING", actor="pipeline",
                                    reason="reopen_new_evidence", ctx={"reopen": True},
                                    now=self._now())
        for name, value in (("vendor", vendor), ("product", product)):
            if value and name in askable:
                self._write_hint(record, name, value, result)
                outcome.written.append(name)
        job.step("saving record", now=self._now())
        self._finish(record, outcome)
        job.close("done", now=self._now())
        return outcome

    # ------------------------------------------------------------------

    def _write_hint(self, record: dict[str, Any], component: str, value: str,
                    result: SearchResult) -> None:
        """Write one search heuristic into a component, pushing whatever
        was there onto ``history`` (provenance is never lost, §11.11)."""
        comp = record.setdefault(component, {"value": None, "source": None,
                                             "confidence": 0.0, "evidence": None})
        if comp.get("value") is not None or comp.get("source"):
            comp.setdefault("history", []).append({
                "value": comp.get("value"), "source": comp.get("source"),
                "confidence": float(comp.get("confidence") or 0.0),
                "evidence": comp.get("evidence"), "at": utc_now(self._now())})
        hit = next((h for h in result.results if h.url), None)
        comp["value"] = value
        comp["source"] = L1_SOURCE
        comp["confidence"] = round(float(self.config.confidence_cap), 2)
        # Evidence is the search result itself, never verified: a snippet is
        # not a fetched page (§6.1 requires evidence for a search-heuristic
        # component; §4.4 requires a fetched page for `verified`).
        comp["evidence"] = ([{"url": hit.url, "snippet": hit.snippet or hit.title or hit.url,
                              "fetched_at": result.fetched_at, "verified": False}] if hit else [])
        comp["note"] = "search heuristic; a candidate for L2, never an answer"

    def _finish(self, record: dict[str, Any], outcome: L1Outcome) -> L1Outcome:
        """Stamp ``enrichment.l1`` and save. Written on **every** pass,
        including the ones that wrote no component: the status is how the
        operator and ``audit --integrity`` know a search was attempted."""
        entry: dict[str, Any] = {"status": outcome.status}
        if outcome.status == "ok":
            cache = self.cache_path(record["input_id"])
            if cache:
                entry["cache"] = cache
        if outcome.provider:
            entry["provider"] = str(outcome.provider)
        record.setdefault("enrichment", {})["l1"] = entry
        outcome.cache = entry.get("cache")
        self.store.save(record, now=self._now())
        return outcome

    def cache_path(self, input_id: str) -> str | None:
        """The ``enrichment.l1.cache`` value: where the cached search
        record landed, relative to the data root. ``None`` when the cache
        has no on-disk path (an in-memory cache in tests) — the key is
        then omitted rather than pointing at a file that does not
        exist."""
        path_for = getattr(self.cache, "path_for", None)
        if path_for is None:
            return None
        try:
            return str(path_for(input_id).relative_to(self.paths.data_root)).replace("\\", "/")
        except (AttributeError, ValueError):
            return str(path_for(input_id)).replace("\\", "/")


__all__ = ["DEFAULT_CONFIDENCE_CAP", "L1_COMPONENTS", "L1_SOURCE", "L1Config", "L1Outcome",
           "L1Runner", "L1RunnerLike", "STATUSES", "build_query", "is_version_like"]
