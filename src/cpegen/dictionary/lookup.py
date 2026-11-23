"""The layered lookup (F10.8 split of ``dictionary.py``).

The runtime side of the dictionary — what the pipeline, the tools and
cpe-ops actually query:

- :class:`LocalDictionary` — in-memory indexes over a snapshot file,
  exposing the same ``candidates_for`` contract as ``NVDClient``.
- :class:`HybridDictionary` — local first, wrapped client on miss.
- :class:`LayeredDictionary` — the three-layer lookup
  NVD -> MotherHacker -> per-origin custom (WP2): the layer boundary the
  cpe-ops vision names as the dictionary-layers edge. Every layer feeds
  the exact same candidate shape into the same ``classify()``/``decide()``
  cascade, so no new M rule is possible here by construction.
"""

from __future__ import annotations

import csv
import gzip
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from ..matcher import PairResolution, VersionRange, clean, decide
from ..nvd import DictEntry, NVDClient
from ..wfn import bind_component, split_formatted_string
from .custom import NIERecord, _entries_from_nie, load_nie_records
from .index import Lookup, PairIndex, VendorAliases, _dict_key
from .paths import DEFAULT_RANGES, DEFAULT_SNAPSHOT

CANDIDATE_CAP = 2_000       # same cap as NVDClient pagination

def load_ranges(path: Path | str = DEFAULT_RANGES
                ) -> dict[tuple[str, str], list[VersionRange]]:
    """Read a ranges snapshot into the per-pair lookup table."""
    path = Path(path)
    opener = gzip.open if path.suffix == ".gz" else open
    out: dict[tuple[str, str], list[VersionRange]] = {}
    with opener(path, "rt", encoding="utf-8") as fh:
        for line in fh:
            raw = json.loads(line)
            out[(raw["v"], raw["p"])] = [VersionRange(*b) for b in raw["r"]]
    return out


@dataclass
class LocalDictionary:
    """In-memory indexes over a snapshot file.

    ``by_pair`` holds every entry (all versions) keyed by
    ``(vendor, product)`` — the M1/M1A/M1B path needs the full version
    list. ``vendor_reps`` and ``product_reps`` hold ONE representative
    entry per distinct ``(vendor, product)`` pair, keyed by vendor and
    by product respectively: classification of the non-pair rules (M1C,
    M2, M2B, M3) only compares vendor/product fields, so one entry per
    pair carries the full signal at a fraction of the candidate volume
    (e.g. vendor ``hp``: 22k entries but far fewer distinct products —
    an un-deduplicated vendor fallback both blew past CANDIDATE_CAP and
    biased the similarity search to an arbitrary slice).
    """

    by_pair: dict[tuple[str, str], list[DictEntry]] = field(
        default_factory=dict)
    vendor_reps: dict[str, list[DictEntry]] = field(default_factory=dict)
    product_reps: dict[str, list[DictEntry]] = field(default_factory=dict)
    index: PairIndex = field(default_factory=PairIndex)
    aliases: VendorAliases = field(default_factory=VendorAliases)
    # Intensional side of the dictionary: version ranges per pair, from
    # the KGCS PlatformConfiguration nodes. Empty unless a ranges
    # snapshot is loaded — the extensional lookup never depends on it.
    ranges: dict = field(default_factory=dict)
    size: int = 0
    hits: int = 0
    misses: int = 0
    # lookup provenance counters (WP1 measurement)
    pair_hits: int = 0
    alias_hits: int = 0
    dice_hits: int = 0

    @classmethod
    def from_entries(cls, entries: Iterable[DictEntry],
                     build_index: bool = True) -> "LocalDictionary":
        """Build indexes directly from entries — no snapshot file.

        Shared with :meth:`load` (the file-backed constructor) precisely
        so a custom layer — a handful of NIE rows (WP2) — gets the exact
        same lookup machinery (pair index, vendor aliases, clean+Dice) as
        the 1.77M-row NVD snapshot: never a smaller reimplementation.
        """
        d = cls()
        parts: dict[tuple[str, str], set[str]] = {}
        live: dict[tuple[str, str], int] = {}
        vendor_cpes: dict[str, int] = {}
        for entry in entries:
            comps = split_formatted_string(entry.cpe_name)
            if len(comps) != 13:
                continue  # counted as invalid at build time
            vendor, product = comps[3], comps[4]
            pair = (vendor, product)
            bucket = d.by_pair.setdefault(pair, [])
            if not bucket:  # first sighting of this pair
                d.vendor_reps.setdefault(vendor, []).append(entry)
                d.product_reps.setdefault(product, []).append(entry)
                parts[pair] = set()
                live[pair] = 0
            bucket.append(entry)
            parts[pair].add(comps[2])
            if not entry.deprecated:
                live[pair] += 1
            vendor_cpes[vendor] = vendor_cpes.get(vendor, 0) + 1
            d.size += 1
        d.aliases = VendorAliases.build(vendor_cpes)
        if build_index:
            for pair, pair_entries in d.by_pair.items():
                d.index.add(pair[0], pair[1],
                            tuple(sorted(parts[pair])), len(pair_entries),
                            all_deprecated=live[pair] == 0)
        return d

    @classmethod
    def load(cls, path: Path | str = DEFAULT_SNAPSHOT,
             build_index: bool = True,
             ranges_path: Path | str | None = None) -> "LocalDictionary":
        path = Path(path)
        opener = gzip.open if path.suffix == ".gz" else open

        def _iter_entries() -> Iterable[DictEntry]:
            with opener(path, "rt", encoding="utf-8") as f:
                for line in f:
                    raw = json.loads(line)
                    yield DictEntry(cpe_name=raw["cpeName"],
                                    cpe_name_id=raw["cpeNameId"],
                                    title=raw["title"],
                                    deprecated=raw["deprecated"])

        d = cls.from_entries(_iter_entries(), build_index=build_index)
        if ranges_path is not None and Path(ranges_path).exists():
            d.ranges = load_ranges(ranges_path)
        return d

    @classmethod
    def from_nie(cls, records: "Iterable[NIERecord]",
                build_index: bool = True) -> "LocalDictionary":
        """Build a custom (MotherHacker or per-origin) layer from NIEs.

        WP2 (docs/reader-league-spec.md §3, §6.3): a NIE
        is a CPE a human and the notary minted together because it does
        not exist in any official dictionary. Loading it through the
        same :meth:`from_entries` path means a title resolves against a
        NIE by the same exact-pair/alias/clean+Dice cascade as against
        the NVD — the only thing that differs is which book answered.
        """
        return cls.from_entries(_entries_from_nie(records),
                                build_index=build_index)

    # ------------------------------------------------- canonical lookup

    def resolve(self, query: str, title: str = "") -> PairResolution:
        """Rank dictionary pairs against a free-text query (clean+Dice).

        ``query`` is raw text (a title, or ``vendor + product``); it is
        cleaned here so the key is symmetric with the dictionary side.
        """
        cleaned = clean(query)
        if not cleaned:
            return PairResolution(query=cleaned)
        return decide(self.index.search(cleaned), title or query,
                      query=cleaned)

    def entries_for_pair(self, vendor: str, product: str) -> list[DictEntry]:
        return self.by_pair.get((vendor, product), [])[:CANDIDATE_CAP]

    def ranges_for(self, vendor: str, product: str) -> list:
        """Version ranges of a pair; empty when no snapshot is loaded."""
        return self.ranges.get((vendor, product), [])

    def lookup(self, vendor: str | None, product: str | None,
               title: str = "", query_mode: str = "both") -> Lookup:
        """The full WP1 lookup: exact pair -> alias -> clean+Dice -> union.

        Cheapest first, and each stage is only reached when the previous
        one found nothing, so the canonicalization cost is paid only by
        the rows that actually need it.

        ``query_mode`` selects what the Dice stage compares against the
        dictionary key: the raw ``title`` (what the playbook validated),
        the extracted ``entities`` (``vendor + product``, free of version
        noise), or ``both`` — title first, entities only when the title
        did not produce an accepted resolution.
        """
        bv = _dict_key(vendor)
        bp = _dict_key(product)
        evidence = title or f"{vendor or ''} {product or ''}"

        if bv and bp:
            exact = self.entries_for_pair(bv, bp)
            if exact:
                self.hits += 1
                self.pair_hits += 1
                # Same decision code as every other stage (shared, never a
                # copy): it is what corrects ``part`` and raises the
                # versioned-family flag on an otherwise perfect hit.
                res = decide(self.index.scored_pair(bv, bp), evidence,
                             query=clean(f"{vendor} {product}"))
                return Lookup(exact, res, "pair",
                              self.ranges_for(bv, bp))
            # Vendor alias table: same product, canonical vendor spelling.
            for canonical in self.aliases.resolve(vendor or ""):
                if canonical == bv:
                    continue
                hit = self.entries_for_pair(canonical, bp)
                if hit:
                    self.hits += 1
                    self.alias_hits += 1
                    res = decide(self.index.scored_pair(canonical, bp),
                                 evidence, query=clean(vendor or ""))
                    return Lookup(hit, res, "alias",
                                  self.ranges_for(canonical, bp))

        entities = f"{vendor or ''} {product or ''}".strip()
        queries: list[str] = []
        if query_mode in ("title", "both") and title:
            queries.append(title)
        if query_mode in ("entities", "both") and entities:
            queries.append(entities)
        if not queries:
            queries = [evidence]

        resolution = PairResolution()
        for query in queries:
            candidate = self.resolve(query, title=evidence)
            if candidate.score > resolution.score:
                resolution = candidate
            if resolution.accepted:
                break
        if resolution.accepted and resolution.winner is not None:
            w = resolution.winner
            entries = self.entries_for_pair(w.vendor, w.product)
            if entries:
                self.hits += 1
                self.dice_hits += 1
                return Lookup(entries, resolution, "dice",
                              self.ranges_for(w.vendor, w.product))

        union = self.candidates_for(vendor, product)
        return Lookup(union, resolution, "union" if union else "miss")

    def candidates_for(self, vendor: str | None,
                       product: str | None) -> list[DictEntry]:
        """Same contract as NVDClient.candidates_for.

        Exact pair first (all versions). On pair miss, the union of the
        vendor's product representatives and the product's entries under
        other vendors — the offline equivalent of the API's vendor
        prefix + keyword fallbacks, and the candidate set the M1C, M2,
        M2B and M3 rules need to be reachable at all.
        """
        if vendor and product:
            results = self.by_pair.get(
                (bind_component(vendor), bind_component(product)), [])
            if results:
                self.hits += 1
                return results[:CANDIDATE_CAP]
        union: list[DictEntry] = []
        seen: set[str] = set()
        if vendor:
            for e in self.vendor_reps.get(bind_component(vendor), []):
                if e.cpe_name not in seen:
                    seen.add(e.cpe_name)
                    union.append(e)
        if product:
            for e in self.product_reps.get(bind_component(product), []):
                if e.cpe_name not in seen:
                    seen.add(e.cpe_name)
                    union.append(e)
        if union:
            self.hits += 1
        else:
            self.misses += 1
        return union[:CANDIDATE_CAP]


class HybridDictionary:
    """Local snapshot first; the (cached, throttled) NVD API on miss.

    Exposes the exact interface the pipeline, tools and agent consume:
    ``candidates_for`` and ``keyword``.
    """

    def __init__(self, local: LocalDictionary, client: NVDClient):
        self.local = local
        self.client = client
        self.api_fallbacks = 0

    def candidates_for(self, vendor: str | None,
                       product: str | None) -> list[DictEntry]:
        results = self.local.candidates_for(vendor, product)
        if results:
            return results
        self.api_fallbacks += 1
        return self.client.candidates_for(vendor, product)

    def lookup(self, vendor: str | None, product: str | None,
               title: str = "") -> Lookup:
        result = self.local.lookup(vendor, product, title=title)
        if result.candidates:
            return result
        self.api_fallbacks += 1
        return Lookup(self.client.candidates_for(vendor, product),
                      result.resolution, "api", result.ranges)

    def keyword(self, keywords: str) -> list[DictEntry]:
        return self.client.keyword(keywords)


class LayeredDictionary:
    """Three-layer dictionary: NVD -> MotherHacker -> per-origin custom.

    WP2 (docs/reader-league-spec.md §3): the lookup
    order is fixed. The first layer that returns candidates answers, and
    ``Lookup.dictionary_source`` names which one it was (``nvd`` |
    ``motherhacker`` | ``<origin>``). This is the ONLY thing layering
    changes — every layer feeds the exact same candidate shape into the
    exact same ``classify()``/``decide()`` cascade (:mod:`cpegen.matcher`),
    so no new M rule is possible here by construction.

    With ``motherhacker=None`` and ``origin=None`` (the default) this
    wraps ``base`` transparently: same candidates, same resolution, same
    ``source``, and ``dictionary_source`` is the only new signal — the
    no-regression contract WP2 is measured against (empty custom layers
    -> identical results and M metrics as NVD-only).
    """

    def __init__(self, base, motherhacker: "LocalDictionary | None" = None,
                origin: "LocalDictionary | None" = None,
                origin_name: str = ""):
        self.base = base
        self.motherhacker = motherhacker
        self.origin = origin
        self.origin_name = origin_name or "origin"

    def _layers(self):
        yield "nvd", self.base
        if self.motherhacker is not None:
            yield "motherhacker", self.motherhacker
        if self.origin is not None:
            yield self.origin_name, self.origin

    def lookup(self, vendor: str | None, product: str | None,
              title: str = "") -> Lookup:
        first: Lookup | None = None
        for name, layer in self._layers():
            lk = lookup_for(layer, vendor, product, title=title)
            if first is None:
                first = lk  # the base layer's Lookup, kept even on a miss
            if lk.candidates:
                lk.dictionary_source = name
                return lk
        assert first is not None  # _layers() always yields "nvd" first
        first.dictionary_source = ""
        return first

    def candidates_for(self, vendor: str | None,
                       product: str | None) -> list[DictEntry]:
        for _, layer in self._layers():
            hits = layer.candidates_for(vendor, product)
            if hits:
                return hits
        return []

    def keyword(self, keywords: str) -> list[DictEntry]:
        # Free-text title search stays on the base (NVD/API) layer: the
        # custom layers are small NIE tables, not a corpus worth scanning.
        fn = getattr(self.base, "keyword", None)
        return fn(keywords) if fn else []


def layered_dictionary(base, motherhacker_path: Path | str | None = None,
                       custom_path: Path | str | None = None,
                       origin: str = "") -> LayeredDictionary:
    """Wrap ``base`` with the optional MotherHacker/origin custom layers.

    Both paths are ``None`` by default: the call is then a transparent
    pass-through (WP2 no-regression contract). Passing one or both loads
    that CSV of NIEs (:func:`load_nie_records`) into a
    :class:`LocalDictionary` layer via :meth:`LocalDictionary.from_nie`.
    """
    mh = (LocalDictionary.from_nie(load_nie_records(motherhacker_path))
         if motherhacker_path else None)
    og = (LocalDictionary.from_nie(load_nie_records(custom_path))
         if custom_path else None)
    return LayeredDictionary(base, motherhacker=mh, origin=og,
                             origin_name=origin)


def lookup_for(client, vendor: str | None, product: str | None,
               title: str = "") -> Lookup:
    """Uniform lookup over any dictionary-ish client.

    ``NVDClient`` has no canonicalization layer, so it degrades to plain
    candidates with no resolution — the pipeline keeps working without a
    local snapshot, only without the WP1 gains.
    """
    fn = getattr(client, "lookup", None)
    if fn is not None:
        return fn(vendor, product, title=title)
    return Lookup(client.candidates_for(vendor, product), None, "api")


def write_alias_table(local: LocalDictionary, out_path: Path) -> int:
    """Materialize the vendor alias table to CSV (playbook §10.3).

    Only keys with more than one canonical spelling, or with a validated
    seed rename pointing at them, are written: those are the rows that
    carry information a bare ``clean()`` does not already give.
    """
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    targets = set(local.aliases.seed.values())
    written = 0
    with open(out_path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["clean_key", "canonical_vendor", "rank", "origin"])
        for key, name, rank in local.aliases.rows():
            variants = local.aliases.variants[key]
            if len(variants) == 1 and key not in targets:
                continue
            origin = "seed" if key in targets else "variant"
            writer.writerow([key, name, rank, origin])
            written += 1
        for src, dst in sorted(local.aliases.seed.items()):
            for rank, name in enumerate(local.aliases.variants[dst]):
                writer.writerow([src, name, rank, "seed-rename"])
                written += 1
    return written
