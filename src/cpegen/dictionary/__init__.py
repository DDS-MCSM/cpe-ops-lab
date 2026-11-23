"""Local CPE dictionary — package facade (F10.8 post-merge split).

Until the merge of cpe-ops (F10.8, 2026-09-01) this was a single 1.2k-line
module mixing four responsibilities; the additive rule (I-9) deferred the
split. It is now a package split by responsibility, and this facade keeps
the full historical surface importable as ``cpegen.dictionary.<name>``:

- :mod:`.build`  — official-layer snapshot building (NVD API / KGCS Neo4j
  fetchers, ``build_snapshot``, ``build_ranges``, ``build_terms_sidecar``).
- :mod:`.custom` — NIE records, the custom-dictionary entries
  (MotherHacker community layer and per-origin/client layers).
- :mod:`.index`  — the canonicalizing index (``PairIndex`` inverted bigram
  search, ``VendorAliases``, the ``Lookup`` result shape).
- :mod:`.lookup` — the runtime lookup: ``LocalDictionary``,
  ``HybridDictionary`` and the three-layer ``LayeredDictionary``
  (NVD -> MotherHacker -> origin), the dictionary-layers boundary.
- :mod:`.paths`  — default snapshot/sidecar locations.
"""

from __future__ import annotations

from .build import (
    FetchPage,
    PAGE_SIZE,
    _api_fetch,
    _entry_from_product,
    _neo4j_fetch,
    _neo4j_ranges_fetch,
    _neo4j_target,
    build_ranges,
    build_snapshot,
    build_terms_sidecar,
)
from .custom import (
    NIE_FIELDS,
    NIERecord,
    _entries_from_nie,
    load_nie_records,
    write_nie_record,
)
from .index import (
    LEGAL_SUFFIXES,
    MIN_ALIAS_STEM,
    SCORE_CAP,
    VENDOR_ALIAS_SEED,
    Lookup,
    PairIndex,
    VendorAliases,
    _dice_from_counts,
    _dict_key,
)
from .lookup import (
    CANDIDATE_CAP,
    HybridDictionary,
    LayeredDictionary,
    LocalDictionary,
    layered_dictionary,
    load_ranges,
    lookup_for,
    write_alias_table,
)
from .paths import DEFAULT_RANGES, DEFAULT_SNAPSHOT, DEFAULT_TERMS
