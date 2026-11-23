"""On-disk :class:`~cpeops.search.base.SearchCache` (session 4b, §3.1).

``data/cache/search/<input_id>.json`` (§6.3): the on-disk twin of
:class:`cpeops.search.base.MemorySearchCache`. Every rule lives in
``base.py`` already — ``get`` is ``read_search_cache`` + ``is_fresh``
(a stale entry is a miss, not an error, and is never deleted); ``put``
refuses through :func:`cpeops.search.base.search_record_errors` and the
"never cache an empty result" rule, then writes atomically
(``cpeops.records.atomic_write_text``, the same ``.tmp`` + ``os.replace``
pattern as :class:`cpeops.fetch.FetchCache`). No sqlite: it does not work
on the mount (project memory ``env_quirks``) — flat JSON only.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from ..records import atomic_write_text
from .base import is_fresh, read_search_cache, search_record_errors


@dataclass
class FileSearchCache:
    """``data/cache/search/<input_id>.json``. ``directory`` must be a path
    under ``data_root`` so :meth:`cpeops.enrich.l1.L1Runner.cache_path` can
    make it relative (it calls ``path_for(input_id).relative_to(data_root)``)."""

    directory: Path
    ttl_days: int = 30
    clock: Callable[[], datetime] | None = None

    def _now(self) -> datetime | None:
        return self.clock() if self.clock else None

    def path_for(self, input_id: str) -> Path:
        return Path(self.directory) / f"{input_id}.json"

    def get(self, input_id: str) -> dict[str, Any] | None:
        record = read_search_cache(self.path_for(input_id))
        if record is None:
            return None
        return record if is_fresh(record, self.ttl_days, self._now()) else None

    def put(self, input_id: str, record: dict[str, Any]) -> Path:
        errors = search_record_errors(record)
        if errors:
            raise ValueError(f"search record for {input_id}: {'; '.join(errors)}")
        if not record.get("results"):
            raise ValueError(f"search record for {input_id}: refusing to cache an empty result")
        path = self.path_for(input_id)
        atomic_write_text(path, json.dumps(record, ensure_ascii=False, indent=1) + "\n")
        return path


__all__ = ["FileSearchCache"]
