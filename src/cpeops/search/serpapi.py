"""SerpApi (Google) search provider (session 4b, docs/session-4b-contract.md §3.2).

Same shape as :mod:`cpeops.search.brave` — see that module's docstring for
the rules both providers share (injectable ``http``, key-free errors, a
200/zero-results answer is not an error).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable

import requests

from .base import SearchError, SearchHit, SearchResult

# (url, params, headers, timeout_s) -> (status, body_text)
SearchHttpFn = Callable[[str, dict, dict, float], "tuple[int, str]"]

DEFAULT_ENDPOINT = "https://serpapi.com/search"


def default_search_http(url: str, params: dict, headers: dict, timeout: float) -> "tuple[int, str]":
    """The one place ``serpapi.py`` touches the network."""
    try:
        resp = requests.get(url, params=params, headers=headers, timeout=timeout)
    except requests.RequestException as exc:
        raise SearchError(f"serpapi: {exc.__class__.__name__}") from exc
    return resp.status_code, resp.text


@dataclass
class SerpApiSearch:
    """``search.provider: serpapi``. ``key`` is accepted but ignored, same
    as :class:`cpeops.search.brave.BraveSearch` (§3.2)."""

    api_key: str
    max_results: int = 10
    timeout_s: float = 20.0
    endpoint: str = DEFAULT_ENDPOINT
    http: SearchHttpFn = default_search_http

    name = "serpapi"

    def search(self, query: str, *, key: str | None = None) -> SearchResult:
        params = {"q": query, "engine": "google", "num": int(self.max_results),
                  "api_key": self.api_key}
        headers = {"Accept": "application/json"}
        try:
            status, body = self.http(self.endpoint, params, headers, self.timeout_s)
        except SearchError:
            raise
        except Exception as exc:                      # any other transport failure
            raise SearchError(f"serpapi: {exc.__class__.__name__}") from exc
        if status != 200:
            raise SearchError(f"serpapi: HTTP {status}")
        try:
            payload = json.loads(body)
        except (json.JSONDecodeError, TypeError) as exc:
            raise SearchError(f"serpapi: unparseable response ({exc.__class__.__name__})") from exc
        if not isinstance(payload, dict):
            raise SearchError("serpapi: unparseable response (not a JSON object)")
        if payload.get("error"):
            # SerpApi answers 200 with an `error` field for a bad key or a
            # rejected query — never echo it, it may quote the key back.
            raise SearchError("serpapi: request rejected")
        raw_results = payload.get("organic_results") or []
        if not isinstance(raw_results, list):
            raise SearchError("serpapi: unparseable response ('organic_results' is not a list)")
        hits: list[SearchHit] = []
        for rank, item in enumerate(raw_results[: int(self.max_results)], 1):
            if not isinstance(item, dict):
                continue
            hits.append(SearchHit(title=str(item.get("title") or ""),
                                   url=str(item.get("link") or ""),
                                   snippet=str(item.get("snippet") or ""),
                                   rank=rank))
        return SearchResult(query=query, provider=self.name, results=hits)


__all__ = ["SerpApiSearch", "SearchHttpFn", "default_search_http", "DEFAULT_ENDPOINT"]
