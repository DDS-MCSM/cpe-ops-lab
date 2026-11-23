"""The canonicalizing index (F10.8 split of ``dictionary.py``).

WP1 step 2 (2026-08-13): the canonicalizing lookup of
`docs/cpe-lookup-playbook.md`, in pure stdlib and fully offline:

- :class:`PairIndex` — one row per distinct ``(vendor, product)`` with
  its ``clean(vendor + product)`` comparison key, its parts, its entry
  count and whether every entry is deprecated, plus an **inverted bigram
  index** over the keys: instead of scoring all 150.578 pairs per title,
  only the pairs that share rare bigrams with the query are scored, with
  a provable no-false-negative bound (see :meth:`PairIndex.search`).
- :class:`VendorAliases` — the materialized vendor alias table of §10.3.
  Coexisting canonical variants (``schneider-electric`` **and**
  ``schneider_electric``) fall out of keying vendors by ``clean()``; the
  TFM seed pairs and the legal-suffix trimming rules are candidate
  generators that are only kept when the target vendor really exists in
  the snapshot — never a blind substitution (docs/match-rules.md).
- :class:`Lookup` — what the notary needs for one row.
"""

from __future__ import annotations

from array import array
from dataclasses import dataclass, field
from typing import Iterable

from ..matcher import MIN_DICE, PairResolution, ScoredPair, bigrams, clean
from ..nvd import DictEntry
from ..wfn import bind_component, normalize_raw

SCORE_CAP = 4_000           # max pairs exactly scored per query (see search)

# --- vendor alias table seed (docs/match-rules.md, actionable #1) -------
# Nine literal renames recovered from cpe_wfn_vendor() of the TFM's R
# package `mitre`; keys and values are clean() keys. Each one is kept
# only if the target vendor exists in the loaded snapshot.
VENDOR_ALIAS_SEED: dict[str, str] = {
    "hewlettpackard": "hp",
    "advancedmicrodevices": "amd",
    # The TFM mapped ASUSTek to "ASUSTEK"; the NVD's own spelling is
    # "asus" (1.198 CPEs) and "asustek" does not exist — retargeted after
    # checking the 2026-07-02 snapshot, which is exactly the validation
    # step that keeps this table from being a blind rewrite.
    "asustekcomputer": "asus",
    "asustekcomputerinc": "asus",
    "asustekcomputerincorporated": "asus",
    "amazonwebservices": "amazon",
    "adobesystems": "adobe",
    "adobesystemsinc": "adobe",
    "adobesystemsincorporated": "adobe",
    # Both R renames of the TFM land on the same real vendor key, which
    # itself has coexisting variants ("r-project" 32 CPEs, "r_project" 1).
    "rcoreteam": "rproject",
    "therfoundation": "rproject",
    "sapxx": "sap",
    # Kept although it does not validate today: "its" is not an NVD
    # vendor, so :meth:`VendorAliases.build` drops it and reports it.
    # Dropping loudly beats carrying a rename that resolves to nothing.
    "internettestingsystems": "its",
}

# Legal-form suffixes (actionable #2). Applied as a *candidate* alias to
# validate against the snapshot, never as a blind rewrite: the TFM itself
# showed the risk by trimming "software"/"soft" with no end anchor.
LEGAL_SUFFIXES: tuple[str, ...] = (
    "corporations", "corporation", "corp", "incorporated", "inc",
    "company", "international", "technologies", "technology", "limited",
    "ltd", "llc", "gmbh", "foundation", "software", "sa", "sl", "spa",
    "sas", "lp", "bv", "ag", "srl",
)
MIN_ALIAS_STEM = 3          # never trim a vendor down to a stub


@dataclass
class PairIndex:
    """Distinct ``(vendor, product)`` pairs plus an inverted bigram index.

    One row per pair (150.578 in the 2026-07-02 snapshot), not per CPE
    entry (1.77M): the version adds nothing to a vendor/product
    similarity search and would multiply the work by twelve.
    """

    vendors: list[str] = field(default_factory=list)
    products: list[str] = field(default_factory=list)
    keys: list[str] = field(default_factory=list)      # clean(vendor+product)
    nbigrams: array = field(default_factory=lambda: array("i"))
    cpes: array = field(default_factory=lambda: array("i"))
    parts: list[tuple[str, ...]] = field(default_factory=list)
    deprecated: bytearray = field(default_factory=bytearray)
    postings: dict[str, array] = field(default_factory=dict)
    ids: dict[tuple[str, str], int] = field(default_factory=dict)
    scans: int = 0            # queries served
    capped: int = 0           # queries whose exact scoring hit SCORE_CAP

    def __len__(self) -> int:
        return len(self.keys)

    def scored_pair(self, vendor: str, product: str,
                    score: float = 1.0) -> list[ScoredPair]:
        """The known part variants of one pair, as scored candidates."""
        pid = self.ids.get((vendor, product))
        if pid is None:
            return [ScoredPair(vendor, product, "", score)]
        dep = bool(self.deprecated[pid])
        return [ScoredPair(vendor, product, part, score, self.cpes[pid], dep)
                for part in self.parts[pid]]

    def add(self, vendor: str, product: str, parts: tuple[str, ...],
            cpes: int, all_deprecated: bool) -> None:
        pid = len(self.keys)
        self.ids[(vendor, product)] = pid
        key = clean(vendor + product)
        self.vendors.append(vendor)
        self.products.append(product)
        self.keys.append(key)
        self.nbigrams.append(max(len(key) - 1, 0))
        self.cpes.append(cpes)
        self.parts.append(parts)
        self.deprecated.append(1 if all_deprecated else 0)
        for b in {key[i:i + 2] for i in range(len(key) - 1)}:
            bucket = self.postings.get(b)
            if bucket is None:
                bucket = self.postings[b] = array("i")
            bucket.append(pid)

    # ---------------------------------------------------------- search

    def search(self, query: str,
               min_score: float = MIN_DICE) -> list[ScoredPair]:
        """Pairs scoring at least ``min_score`` against a cleaned query.

        The pre-filter is admissible — it cannot drop a pair that would
        have passed the threshold, except through the documented cap.
        Reasoning: a pair can only reach Dice ``T`` if its shared bigram
        mass with the query is at least ``T*(nA+nB)/2``. Posting lists
        are visited from the rarest bigram upwards and the walk stops as
        soon as the query mass still unvisited, ``U``, is too small for
        any pair to reach ``T`` on the unvisited bigrams alone
        (``2U/(nA+nB_min) < T``, with ``nB_min`` the shortest key that
        could still reach ``T``). Everything scanned then carries an
        upper bound ``2*(seen+U)/(nA+nB)`` on its true score; only pairs
        whose bound clears ``T`` are scored exactly.

        The 43 bigrams that occur in more than 10% of the pairs
        (``fi``/``ir``/``rm``/``wa`` — "firmware" — plus ``re``/``er``…)
        are exactly the ones this leaves unvisited, which is where the
        speedup comes from.
        """
        self.scans += 1
        qc = bigrams(query)
        na = sum(qc.values())
        if not na:
            return []
        nb_min = min_score * na / (2 - min_score)
        budget = min_score * (na + nb_min) / 2
        order = sorted(qc, key=lambda b: len(self.postings.get(b, ())))
        unseen = float(na)
        seen: dict[int, int] = {}
        for b in order:
            if unseen < budget:
                break
            unseen -= qc[b]
            bucket = self.postings.get(b)
            if bucket is None:
                continue
            mult = qc[b]
            for pid in bucket:
                seen[pid] = seen.get(pid, 0) + mult
        if not seen:
            return []

        # Length filter: shared mass never exceeds either side's own mass,
        # so a key shorter than ``lo`` or longer than ``hi`` cannot reach
        # ``min_score`` however well it overlaps. Checked first because it
        # is two comparisons and discards most of the scanned pairs.
        lo = min_score * na / (2 - min_score)
        hi = (2 - min_score) * na / min_score
        bounded: list[tuple[float, int]] = []
        nbg = self.nbigrams
        for pid, hit in seen.items():
            nb = nbg[pid]
            if nb < lo or nb > hi:
                continue
            reach = hit + unseen
            if nb < reach:
                reach = nb
            if 2 * reach >= min_score * (na + nb):
                bounded.append((reach / (na + nb), pid))
        if len(bounded) > SCORE_CAP:
            # Deliberate, reported cap: no silent truncation. The bound is
            # monotone in the true score, so the survivors are the most
            # promising ones.
            bounded.sort(key=lambda t: -t[0])
            del bounded[SCORE_CAP:]
            self.capped += 1

        out: list[ScoredPair] = []
        for _, pid in bounded:
            score = _dice_from_counts(qc, na, self.keys[pid],
                                      self.nbigrams[pid])
            if score < min_score:
                continue
            dep = bool(self.deprecated[pid])
            for part in self.parts[pid]:
                out.append(ScoredPair(vendor=self.vendors[pid],
                                      product=self.products[pid],
                                      part=part, score=score,
                                      cpes=self.cpes[pid], deprecated=dep))
        return out


def _dict_key(value: str | None) -> str:
    """Free-text attribute value -> the dictionary's own component form.

    ``normalize_raw`` first (lowercase, spaces to underscores) so that a
    caller holding raw text — the agent's tools, a hand-typed query —
    reaches the same index cell as the pipeline, which normalizes before
    binding. Idempotent on already-normalized values.
    """
    if not value:
        return ""
    return bind_component(normalize_raw(value))


def _dice_from_counts(qc: dict, na: int, key: str, nb: int) -> float:
    """Multiset Dice of a pre-counted query against a stored key.

    Identical to ``matcher.dice`` by construction (there is a test), but
    written as a single walk over the key with no ``Counter`` allocation:
    this runs a few thousand times per title and was 58% of lookup time
    when it built two Counters and intersected them.
    """
    if not nb:
        return 0.0
    common = 0
    used: dict[str, int] = {}
    get_q = qc.get
    get_u = used.get
    for i in range(nb):
        b = key[i:i + 2]
        taken = get_u(b, 0)
        if taken < get_q(b, 0):
            used[b] = taken + 1
            common += 1
    return 2 * common / (na + nb)


@dataclass
class VendorAliases:
    """Materialized vendor alias table (playbook §10.3).

    ``variants`` is the table itself: every ``clean()`` vendor key of the
    snapshot mapped to the canonical spellings that share it, ordered by
    CPE volume. This is what makes coexisting variants a lookup instead
    of a runtime problem — ``schneiderelectric`` resolves to BOTH
    ``schneider-electric`` (2.767 CPEs) and ``schneider_electric`` (38),
    and resolving only one would be a silent loss of coverage (§2.1).

    ``seed`` holds the TFM literal renames that survived validation
    against this snapshot; the legal-suffix rules are applied at query
    time by :meth:`resolve` and likewise only accepted when the trimmed
    stem is a vendor the dictionary actually knows.
    """

    variants: dict[str, list[str]] = field(default_factory=dict)
    seed: dict[str, str] = field(default_factory=dict)
    dropped_seed: list[str] = field(default_factory=list)

    @classmethod
    def build(cls, vendor_cpes: dict[str, int]) -> "VendorAliases":
        variants: dict[str, list[str]] = {}
        for vendor in vendor_cpes:
            variants.setdefault(clean(vendor), []).append(vendor)
        for key, names in variants.items():
            names.sort(key=lambda v: (-vendor_cpes[v], v))
        seed, dropped = {}, []
        for src, dst in VENDOR_ALIAS_SEED.items():
            (seed.__setitem__(src, dst) if dst in variants
             else dropped.append(f"{src}->{dst}"))
        return cls(variants=variants, seed=seed, dropped_seed=sorted(dropped))

    def keys_for(self, vendor: str) -> list[str]:
        """Clean vendor keys to try, best first, deduplicated."""
        key = clean(vendor)
        out = [key]
        target = self.seed.get(key)
        if target:
            out.append(target)
        for suffix in LEGAL_SUFFIXES:
            if key.endswith(suffix) and len(key) - len(suffix) >= MIN_ALIAS_STEM:
                stem = key[:-len(suffix)]
                if stem in self.variants and stem not in out:
                    out.append(stem)
        return [k for i, k in enumerate(out) if k not in out[:i]]

    def resolve(self, vendor: str) -> list[str]:
        """Canonical dictionary vendor spellings for a free-text vendor."""
        out: list[str] = []
        for key in self.keys_for(vendor):
            for name in self.variants.get(key, ()):
                if name not in out:
                    out.append(name)
        return out

    def rows(self) -> Iterable[tuple[str, str, int]]:
        """The materialized table, one row per (key, canonical, rank)."""
        for key in sorted(self.variants):
            for rank, name in enumerate(self.variants[key]):
                yield (key, name, rank)


@dataclass
class Lookup:
    """What the notary needs for one row: candidates plus resolution."""

    candidates: list[DictEntry] = field(default_factory=list)
    resolution: PairResolution | None = None
    source: str = "miss"   # pair | alias | dice | union | api | miss
    ranges: list = field(default_factory=list)  # VersionRange of the pair
    # Which BOOK answered (WP2, docs/reader-league-spec.md
    # §3): "nvd" | "motherhacker" | "<origin>", or "" when nothing in any
    # layer matched. Orthogonal to ``source`` (the lookup *mechanism*
    # inside one book — pair/alias/dice/union/api). Never a new M rule:
    # every layer feeds the same candidate list into the same
    # classify()/decide() cascade; this column only records provenance.
    dictionary_source: str = ""
