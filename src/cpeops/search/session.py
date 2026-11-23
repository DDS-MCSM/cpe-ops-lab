"""``search.provider: session`` — the interactive session as a *recording*
search provider (ARCHITECTURE.md §4.3, decision 2026-08-25, session 4c).

Domain. Unattended batches need a script-only provider (``brave`` /
``serpapi`` / ``none``); the interactive session (Claude with WebSearch /
the Chrome extension / Playwright) is not one of those — it is a person
(or the model acting for one) driving tools with judgement, exactly what
ARCHITECTURE §1.2 keeps out of L1 ("workers are scripts, not agents").
The meeting point is this module: the session performs the query with its
own tools *outside* L1 entirely and imports the hits through
``cpeops search --import`` (``cpeops.cli.cmd_search``), validated as a
§6.3 record and cached exactly like a live ``brave``/``serpapi`` result.
From there L1's cache lookup, the heuristics, L2, resolve-again, replay
and ``audit --integrity`` run unchanged — they only ever see a §6.3 cache
record and do not know or care which provider produced it.

Implementation. :class:`SessionSearch` is wired by ``_l1_factory`` when
``search.provider: session`` exactly like ``brave``/``serpapi`` are, so
the seam (``L1Runner(..., search=provider, cache=cache, ...)``) does not
change. But it never actually searches: :meth:`SessionSearch.search` is
reached only on a cache miss (``L1Runner.enrich_record`` checks the cache
first) and always raises :class:`~cpeops.search.base.SearchError`. That
turns a cache miss into ``enrichment.l1.status = "unavailable"`` — the
same outcome a dead Brave endpoint produces — never a live call. This is
what makes ``search.provider: session`` "cache-only": the only way a
record gets an ``ok`` L1 pass is a prior ``cpeops search --import``.
"""

from __future__ import annotations

from dataclasses import dataclass

from .base import SearchError, SearchResult

NAME = "session"


@dataclass
class SessionSearch:
    """A :class:`~cpeops.search.base.SearchProvider` that never searches.

    Exists only to be wired into the same seam as ``brave``/``serpapi``.
    Reaching :meth:`search` means the on-disk cache had nothing for this
    ``input_id`` — the record needs a ``cpeops search --import`` first."""

    name: str = NAME

    def search(self, query: str, *, key: str | None = None) -> SearchResult:
        raise SearchError(
            f"session: no cached search for {key or '<input_id>'}; record one first with "
            f"`cpeops search --import <hits.json> --input-id {key or '<input_id>'} "
            f"--identity <who>`")


__all__ = ["NAME", "SessionSearch"]
