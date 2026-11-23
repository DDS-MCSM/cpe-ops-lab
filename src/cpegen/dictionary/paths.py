"""Default on-disk locations of the dictionary snapshots and sidecars."""

from __future__ import annotations

from pathlib import Path

DEFAULT_SNAPSHOT = Path("data/cache/cpe_dictionary.jsonl.gz")
DEFAULT_RANGES = Path("data/cache/cpe_ranges.jsonl.gz")
DEFAULT_TERMS = Path("data/cache/cpe_terms.json.gz")
