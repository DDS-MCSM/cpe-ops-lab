"""L1 search contract — one interface, interchangeable backends (ARCHITECTURE.md §4.3, §6.3).

Domain. L1 asks the open web one cheap question — "who makes this and
what is it called?" — and keeps three things: a vendor hint, a product
hint and the URLs L2 will read. None of them is trusted on its own: the
hints are capped at ``l1.confidence_cap`` (0.50) and can never make a
record RESOLVED, and the URLs are only context.

Implementation. This module is the **contract**, written in session 4a
and frozen for session 4b:

- :class:`SearchHit` / :class:`SearchResult` — what any provider returns.
- :class:`SearchProvider` — the duck type ``brave`` / ``serpapi``
  implement (``name``, ``search(query, key=…)``, injectable ``http``,
  :class:`SearchError` on transport failure).
- :class:`SearchCache` — the cache interface (``get`` honours
  ``ttl_days``; ``put`` is **never** called on an error or empty result,
  §4.3 "if the search fails, write nothing"). The on-disk implementation
  is session 4b; :class:`MemorySearchCache` serves the tests.
- :class:`ScriptedSearch` / :class:`ReplaySearch` — offline providers
  keyed by ``input_id``, so the seam is testable with no network and no
  key.
- Aggregator domains (:func:`load_aggregators`, :func:`is_aggregator`)
  and URL ordering (:func:`order_urls`) — deterministic rules shared by
  L1 (vendor candidate) and L2 (which pages to fetch).

The cache record is the §6.3 shape::

    {query, provider, fetched_at, ttl_days, results: [{title, url, domain, snippet, rank}]}

:func:`search_record_errors` is the single validator of that shape: the
cache writes through it, and ``cpeops audit --integrity`` reads through
it (check ``search_cache_valid``).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Protocol, runtime_checkable
import re
from urllib.parse import urlsplit

from cpegen.matcher import clean

from ..records import utc_now

SEARCH_FIELDS = ("query", "provider", "fetched_at", "ttl_days", "results")
HIT_FIELDS = ("title", "url", "domain", "snippet", "rank")
AGGREGATORS_FILE = "config/aggregators.txt"
DEFAULT_TTL_DAYS = 30
DEFAULT_MAX_RESULTS = 10

# Registrable-domain heuristic (§4.3): the last two labels of the host,
# except when those two labels are a known second-level suffix, where the
# last three are taken. No Public Suffix List dependency (ROADMAP "no new
# runtime dependency"); the list below covers the suffixes that appear in
# software vendor domains. A miss is conservative in the safe direction:
# it makes the domain look *more* specific, never less.
SECOND_LEVEL_SUFFIXES = frozenset({
    "co.uk", "org.uk", "ac.uk", "gov.uk", "me.uk", "net.uk", "sch.uk", "ltd.uk", "plc.uk",
    "com.au", "net.au", "org.au", "edu.au", "gov.au", "asn.au", "id.au",
    "co.nz", "net.nz", "org.nz", "govt.nz", "ac.nz",
    "co.jp", "or.jp", "ne.jp", "ac.jp", "go.jp", "gr.jp",
    "co.kr", "or.kr", "ne.kr", "re.kr", "go.kr",
    "co.za", "org.za", "net.za", "gov.za", "ac.za",
    "com.br", "net.br", "org.br", "gov.br", "edu.br",
    "com.cn", "net.cn", "org.cn", "gov.cn", "edu.cn", "ac.cn",
    "co.in", "net.in", "org.in", "gov.in", "edu.in", "ac.in",
    "com.mx", "com.ar", "com.co", "com.pe", "com.uy", "com.ve",
    "com.tr", "com.sg", "com.hk", "com.tw", "com.my", "com.ph", "com.vn",
    "com.pl", "com.ua", "com.ru", "com.pk", "com.eg", "com.sa",
    "co.il", "org.il", "net.il", "ac.il", "gov.il",
    "co.id", "or.id", "web.id", "go.id",
    "co.th", "in.th", "ac.th", "go.th",
})


class SearchError(RuntimeError):
    """Transport failure of a search provider (network, HTTP, bad payload).

    L1 turns it into ``enrichment.l1.status = "unavailable"`` and writes
    **nothing** into the record's components (§4.3)."""


# ------------------------------------------------------------- domains

_HOST = re.compile(r"^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$")


def domain_of(url: str) -> str:
    """Lowercase host of ``url`` without ``www.`` and without the port.
    Anything that is not a host — free text, an empty string, an
    unparseable URL — yields ``""`` rather than a pretend domain."""
    if not url:
        return ""
    text = str(url).strip()
    if "//" not in text:
        text = "//" + text
    host = (urlsplit(text).hostname or "").lower().strip(".")
    if host.startswith("www."):
        host = host[4:]
    return host if _HOST.match(host) else ""


def registrable_domain(host: str) -> str:
    """Registrable domain of a host, by the documented heuristic (see the
    module doc and :data:`SECOND_LEVEL_SUFFIXES`)."""
    host = (host or "").lower().strip(".")
    if host.startswith("www."):
        host = host[4:]
    labels = [l for l in host.split(".") if l]
    if len(labels) <= 2:
        return ".".join(labels)
    last_two = ".".join(labels[-2:])
    if last_two in SECOND_LEVEL_SUFFIXES:
        return ".".join(labels[-3:])
    return last_two


def load_aggregators(path: Path | str) -> frozenset[str]:
    """Read ``config/aggregators.txt``: one domain per line, ``#``
    comments, blank lines ignored. Entries may be hosts
    (``nvd.nist.gov``) or registrable domains (``github.com``).

    A missing file raises :class:`FileNotFoundError` on purpose: an empty
    aggregator set would let ``wikipedia.org`` become a vendor candidate,
    which is worse than refusing to run L1."""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"aggregator list not found: {p}")
    out: set[str] = set()
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip().lower()
        if not line:
            continue
        out.add(domain_of(line) or line)
    return frozenset(out)


def is_aggregator(domain: str, aggregators: Iterable[str]) -> bool:
    """True when ``domain`` (or any of its parent domains down to the
    registrable one) is listed as an aggregator."""
    host = domain_of(domain) or (domain or "").lower().strip(".")
    if not host:
        return False
    known = set(aggregators or ())
    labels = host.split(".")
    for i in range(len(labels) - 1):
        if ".".join(labels[i:]) in known:
            return True
    return False


# ---------------------------------------------------------------- data

@dataclass(frozen=True)
class SearchHit:
    """One result row. ``rank`` is 1-based, in provider order."""

    title: str
    url: str
    snippet: str = ""
    rank: int = 0
    domain: str = ""

    def __post_init__(self) -> None:
        if not self.domain:
            object.__setattr__(self, "domain", domain_of(self.url))

    def to_dict(self) -> dict[str, Any]:
        return {"title": self.title, "url": self.url, "domain": self.domain,
                "snippet": self.snippet, "rank": int(self.rank)}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "SearchHit":
        return cls(title=str(raw.get("title") or ""), url=str(raw.get("url") or ""),
                   snippet=str(raw.get("snippet") or ""), rank=int(raw.get("rank") or 0),
                   domain=str(raw.get("domain") or ""))


@dataclass
class SearchResult:
    """What every provider returns. ``error`` set = nothing may be cached
    and nothing may be written into the record (§4.3)."""

    query: str
    provider: str
    fetched_at: str = ""
    results: list[SearchHit] = field(default_factory=list)
    error: str | None = None

    def __post_init__(self) -> None:
        if not self.fetched_at:
            self.fetched_at = utc_now()

    @property
    def ok(self) -> bool:
        return self.error is None

    @property
    def empty(self) -> bool:
        return not self.results

    @property
    def status(self) -> str:
        """The ``enrichment.l1.status`` this result implies."""
        if not self.ok:
            return "unavailable"
        return "empty" if self.empty else "ok"

    def to_record(self, ttl_days: int = DEFAULT_TTL_DAYS) -> dict[str, Any]:
        """The §6.3 cache record. Only meaningful when :attr:`ok`."""
        return {"query": self.query, "provider": self.provider, "fetched_at": self.fetched_at,
                "ttl_days": int(ttl_days), "results": [h.to_dict() for h in self.results]}

    @classmethod
    def from_record(cls, raw: dict[str, Any]) -> "SearchResult":
        return cls(query=str(raw.get("query") or ""), provider=str(raw.get("provider") or ""),
                   fetched_at=str(raw.get("fetched_at") or ""),
                   results=[SearchHit.from_dict(h) for h in (raw.get("results") or [])])


def search_record_errors(record: Any) -> list[str]:
    """Why ``record`` is not a §6.3 search cache record (empty = fine).
    The single shape check: the cache writes through it and
    ``audit --integrity`` reads through it."""
    if not isinstance(record, dict):
        return ["not a JSON object"]
    errors = [f"missing {f!r}" for f in SEARCH_FIELDS if f not in record]
    if errors:
        return errors
    if not isinstance(record.get("query"), str) or not record["query"].strip():
        errors.append("query must be a non-empty string")
    if not isinstance(record.get("provider"), str) or not record["provider"].strip():
        errors.append("provider must be a non-empty string")
    if not isinstance(record.get("fetched_at"), str) or not record["fetched_at"].strip():
        errors.append("fetched_at must be an ISO-8601 string")
    ttl = record.get("ttl_days")
    if isinstance(ttl, bool) or not isinstance(ttl, int) or ttl < 0:
        errors.append("ttl_days must be a non-negative integer")
    # Optional provenance keys (session 4c, the ``session`` provider):
    # ``engine`` names the tool that ran the query (WebSearch, the Chrome
    # extension, Playwright...), ``recorded_at`` is free-form provenance
    # distinct from ``fetched_at``. Neither is required; when present each
    # must be a non-empty string, same rule as the mandatory string fields.
    for optional in ("engine", "recorded_at"):
        if optional in record and (not isinstance(record[optional], str) or not record[optional].strip()):
            errors.append(f"{optional} must be a non-empty string when present")
    results = record.get("results")
    if not isinstance(results, list):
        return errors + ["results must be a list"]
    for n, hit in enumerate(results):
        if not isinstance(hit, dict):
            errors.append(f"results[{n}]: not an object")
            continue
        for f in HIT_FIELDS:
            if f not in hit:
                errors.append(f"results[{n}]: missing {f!r}")
        url = hit.get("url")
        if not isinstance(url, str) or not url.strip():
            errors.append(f"results[{n}]: url must be a non-empty string")
        elif not domain_of(url):
            errors.append(f"results[{n}]: url {url!r} has no host")
        rank = hit.get("rank")
        if isinstance(rank, bool) or not isinstance(rank, int):
            errors.append(f"results[{n}]: rank must be an integer")
    return errors


def read_search_cache(path: Path | str) -> dict[str, Any] | None:
    """Read a §6.3 search cache record from disk. A missing, unreadable or
    malformed file is ``None`` — never an exception and never a partial
    record: an unreadable source means "write nothing" (§9)."""
    p = Path(path)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeDecodeError):
        return None
    if search_record_errors(data):
        return None
    return data


def parse_ts(text: str) -> datetime | None:
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def is_fresh(record: dict[str, Any], ttl_days: int | None = None,
             now: datetime | None = None) -> bool:
    """Is a cached search record still within its TTL? ``ttl_days`` of 0
    (or negative) means "never expires"; an unparseable ``fetched_at``
    counts as stale."""
    ttl = int(record.get("ttl_days") if ttl_days is None else ttl_days)
    if ttl <= 0:
        return True
    stamp = parse_ts(record.get("fetched_at") or "")
    if stamp is None:
        return False
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    reference = now or datetime.now(timezone.utc)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)
    return reference - stamp <= timedelta(days=ttl)


# ------------------------------------------------------------ interfaces

@runtime_checkable
class SearchProvider(Protocol):
    """What ``brave`` / ``serpapi`` / the offline providers implement.

    ``name`` is the provider id stamped into the cache record.
    ``search`` returns a :class:`SearchResult`; a transport failure raises
    :class:`SearchError` (the caller writes ``status: unavailable`` and
    nothing else). ``key`` is the record's ``input_id``: live providers
    ignore it, fixture-backed providers key their answers on it — the
    same shape as ``Provider.complete_json(..., key=(input_id, component))``.
    Live implementations take an injectable ``http`` callable so the tests
    never touch the network."""

    name: str

    def search(self, query: str, *, key: str | None = None) -> SearchResult: ...


@runtime_checkable
class SearchCache(Protocol):
    """``data/cache/search/<input_id>.json`` (§6.3), or any store with the
    same two operations.

    ``get`` returns the cached record only while it is within
    ``ttl_days`` (a stale entry is a miss, not an error). ``put`` writes
    the record of a successful, non-empty search and returns where it
    landed; it is **never** called on an error or an empty result — that
    is the "write nothing" rule, enforced by the caller and asserted by
    the tests."""

    def get(self, input_id: str) -> dict[str, Any] | None: ...

    def put(self, input_id: str, record: dict[str, Any]) -> Any: ...


@dataclass
class MemorySearchCache:
    """In-memory :class:`SearchCache` for tests and dry runs. The on-disk
    implementation (``cpeops.search.cache``) is session 4b and must behave
    identically."""

    ttl_days: int = DEFAULT_TTL_DAYS
    clock: Callable[[], datetime] | None = None
    records: dict[str, dict[str, Any]] = field(default_factory=dict)
    puts: int = 0

    def _now(self) -> datetime | None:
        return self.clock() if self.clock else None

    def get(self, input_id: str) -> dict[str, Any] | None:
        record = self.records.get(input_id)
        if record is None:
            return None
        return record if is_fresh(record, self.ttl_days, self._now()) else None

    def put(self, input_id: str, record: dict[str, Any]) -> str:
        errors = search_record_errors(record)
        if errors:
            raise ValueError(f"search record for {input_id}: {'; '.join(errors)}")
        if not record["results"]:
            raise ValueError(f"search record for {input_id}: refusing to cache an empty result")
        self.records[input_id] = json.loads(json.dumps(record))
        self.puts += 1
        return input_id


# ------------------------------------------------------- offline providers

@dataclass
class ScriptedSearch:
    """Offline provider keyed by ``input_id``. A value may be a
    :class:`SearchResult`, a §6.3 record dict, a list of hit dicts, or an
    exception instance to raise (transport-failure path). An unknown key
    yields an empty result — the ``status: empty`` path."""

    answers: dict[str, Any] = field(default_factory=dict)
    name: str = "scripted"
    calls: list[tuple[str, str | None]] = field(default_factory=list)

    def search(self, query: str, *, key: str | None = None) -> SearchResult:
        self.calls.append((query, key))
        answer = self.answers.get(key) if key is not None else None
        if isinstance(answer, BaseException):
            raise answer
        if answer is None:
            return SearchResult(query=query, provider=self.name, results=[])
        if isinstance(answer, SearchResult):
            return SearchResult(query=query, provider=self.name, fetched_at=answer.fetched_at,
                                results=list(answer.results), error=answer.error)
        if isinstance(answer, dict):
            result = SearchResult.from_record(answer)
            return SearchResult(query=query, provider=self.name, fetched_at=result.fetched_at,
                                results=result.results)
        hits = [h if isinstance(h, SearchHit) else SearchHit.from_dict(h) for h in answer]
        hits = [h if h.rank else SearchHit(h.title, h.url, h.snippet, i, h.domain)
                for i, h in enumerate(hits, 1)]
        return SearchResult(query=query, provider=self.name, results=hits)


@dataclass
class ReplaySearch:
    """Serves search records from a replay capture (``search`` section,
    keyed by ``input_id``). A key absent from the capture is an *error*
    result, not an empty one: the capture cannot prove the search
    returned nothing (the same rule as :class:`cpeops.fetch.ReplayFetcher`)."""

    records: dict[str, dict[str, Any]] = field(default_factory=dict)
    name: str = "replay"

    def search(self, query: str, *, key: str | None = None) -> SearchResult:
        raw = self.records.get(key or "")
        if raw is None:
            return SearchResult(query=query, provider=self.name,
                                error=f"replay: no search for {key} in the capture")
        result = SearchResult.from_record(raw)
        return SearchResult(query=raw.get("query") or query, provider=result.provider or self.name,
                            fetched_at=result.fetched_at, results=result.results)


# ------------------------------------------------------------ url order

def order_urls(results: Iterable[Any], *, vendor: str | None = None,
               aggregators: Iterable[str] = (), limit: int = 3,
               allow_aggregators: bool = True) -> list[str]:
    """The URLs L2 reads (§4.3): up to ``limit``, **non-aggregator first,
    vendor-domain first within those**, provider rank preserved otherwise.

    Aggregator URLs are appended only as filler, and only when
    ``allow_aggregators`` (``fetch.allow_non_vendor_domains``): they are
    legitimate *context* but never vendor evidence, so they must never
    push a vendor page out of the list. Duplicate URLs are dropped,
    keeping the first occurrence.

    ``vendor`` is matched against the first label of the registrable
    domain through ``cpegen.matcher.clean`` (so ``schneider-electric``
    matches ``schneider-electric.com``)."""
    known = set(aggregators or ())
    wanted = clean(vendor) if vendor else ""
    vendor_first: list[tuple[int, str]] = []
    other: list[tuple[int, str]] = []
    filler: list[tuple[int, str]] = []
    for n, item in enumerate(results or []):
        hit = item if isinstance(item, SearchHit) else SearchHit.from_dict(item)
        if not hit.url:
            continue
        rank = hit.rank or (n + 1)
        domain = hit.domain or domain_of(hit.url)
        if is_aggregator(domain, known):
            filler.append((rank, hit.url))
            continue
        label = registrable_domain(domain).split(".")[0]
        if wanted and label and clean(label) == wanted:
            vendor_first.append((rank, hit.url))
        else:
            other.append((rank, hit.url))
    ordered = [u for _, u in sorted(vendor_first, key=lambda it: it[0])]
    ordered += [u for _, u in sorted(other, key=lambda it: it[0])]
    if allow_aggregators:
        ordered += [u for _, u in sorted(filler, key=lambda it: it[0])]
    out: list[str] = []
    for url in ordered:
        if url not in out:
            out.append(url)
        if len(out) >= max(0, int(limit)):
            break
    return out


__all__ = ["AGGREGATORS_FILE", "DEFAULT_MAX_RESULTS", "DEFAULT_TTL_DAYS", "HIT_FIELDS",
           "MemorySearchCache", "ReplaySearch", "SEARCH_FIELDS", "SECOND_LEVEL_SUFFIXES",
           "ScriptedSearch", "SearchCache", "SearchError", "SearchHit", "SearchProvider",
           "SearchResult", "domain_of", "is_aggregator", "is_fresh", "load_aggregators",
           "order_urls", "parse_ts", "read_search_cache", "registrable_domain",
           "search_record_errors"]
