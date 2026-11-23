"""L1 search — one interface, interchangeable implementations (ARCHITECTURE.md §4.3).

``base`` holds the contract (session 4a); ``brave`` / ``serpapi`` / ``cache``
are the implementations (session 4b); ``session`` (session 4c) is the
recording provider fed by ``cpeops search --import``. Nothing here touches
the network at import time.
"""

from .base import (  # noqa: F401
    AGGREGATORS_FILE,
    MemorySearchCache,
    ReplaySearch,
    ScriptedSearch,
    SearchCache,
    SearchError,
    SearchHit,
    SearchProvider,
    SearchResult,
    domain_of,
    is_aggregator,
    is_fresh,
    load_aggregators,
    order_urls,
    read_search_cache,
    registrable_domain,
    search_record_errors,
)
from .brave import BraveSearch  # noqa: F401
from .cache import FileSearchCache  # noqa: F401
from .serpapi import SerpApiSearch  # noqa: F401
from .session import SessionSearch  # noqa: F401

__all__ = ["AGGREGATORS_FILE", "BraveSearch", "FileSearchCache", "MemorySearchCache",
           "ReplaySearch", "ScriptedSearch", "SearchCache", "SearchError", "SearchHit",
           "SearchProvider", "SearchResult", "SerpApiSearch", "SessionSearch", "domain_of",
           "is_aggregator", "is_fresh", "load_aggregators", "order_urls", "read_search_cache",
           "registrable_domain", "search_record_errors"]
