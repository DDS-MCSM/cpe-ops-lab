"""Brave Search provider (session 4b, docs/session-4b-contract.md §3.2).

The one live implementation of :class:`cpeops.search.base.SearchProvider`
alongside :mod:`cpeops.search.serpapi`. ``http`` is injectable exactly like
:func:`cpeops.fetch.default_http`: the tests never touch the network, never
see a key, and never fabricate a search result.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable

import requests

from .base import SearchError, SearchHit, SearchResult

# (url, params, headers, timeout_s) -> (status, body_text)
SearchHttpFn = Callable[[str, dict, dict, float], "tuple[int, str]"]

DEFAULT_ENDPOINT = "https://api.search.brave.com/res/v1/web/search"


def default_search_http(url: str, params: dict, headers: dict, timeout: float) -> "tuple[int, str]":
    """The one place ``brave.py`` touches the network."""
    try:
        resp = requests.get(url, params=params, headers=headers, timeout=timeout)
    except requests.RequestException as exc:
        raise SearchError(f"brave: {exc.__class__.__name__}") from exc
    return resp.status_code, resp.text


@dataclass
class BraveSearch:
    """``search.provider: brave``. ``key`` (the record's ``input_id``) is
    accepted but ignored — a live provider answers the same way for
    everyone; the parameter exists so fixture-backed providers can key
    their answers on it (§3.2)."""

    api_key: str
    max_results: int = 10
    timeout_s: float = 20.0
    endpoint: str = DEFAULT_ENDPOINT
    http: SearchHttpFn = default_search_http

    name = "brave"

    def search(self, query: str, *, key: str | None = None) -> SearchResult:
        headers = {"Accept": "application/json", "X-Subscription-Token": self.api_key}
        params = {"q": query, "count": int(self.max_results)}
        try:
            status, body = self.http(self.endpoint, params, headers, self.timeout_s)
        except SearchError:
            raise
        except Exception as exc:                      # any other transport failure
            raise SearchError(f"brave: {exc.__class__.__name__}") from exc
        if status != 200:
            raise SearchError(f"brave: HTTP {status}")
        try:
            payload = json.loads(body)
        except (json.JSONDecodeError, TypeError) as exc:
            raise SearchError(f"brave: unparseable response ({exc.__class__.__name__})") from exc
        if not isinstance(payload, dict):
            raise SearchError("brave: unparseable response (not a JSON object)")
        raw_results = ((payload.get("web") or {}).get("results")) or []
        if not isinstance(raw_results, list):
            raise SearchError("brave: unparseable response ('web.results' is not a list)")
        hits: list[SearchHit] = []
        for rank, item in enumerate(raw_results[: int(self.max_results)], 1):
            if not isinstance(item, dict):
                continue
            hits.append(SearchHit(title=str(item.get("title") or ""),
                                   url=str(item.get("url") or ""),
                                   snippet=str(item.get("description") or ""),
                                   rank=rank))
        # A 200 with zero results is not an error (§4.3): the caller writes
        # `status: empty`, never `unavailable`.
        return SearchResult(query=query, provider=self.name, results=hits)


__all__ = ["BraveSearch", "SearchHttpFn", "default_search_http", "DEFAULT_ENDPOINT"]
