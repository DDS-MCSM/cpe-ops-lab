"""L0 over records — resolve against the dictionaries without any model (ARCHITECTURE.md §4.1, §4.2, §4.5).

Domain. Try to find the software in the dictionaries: an exact pair hit,
an alias hit, or a fuzzy (clean+Dice) hit with a margin over the
runner-up. A hit must be unambiguous; if two pairs are close, the system
lists them and does not pick. Version comes only from the input. The
outcome is written per component (value, source, confidence, evidence)
and the record moves through :class:`cpeops.tracker.Tracker` only.

Implementation. Everything that decides is the frozen ``cpegen`` engine
(§2.2): ``LocalDictionary.lookup`` (pair → alias → Dice → union),
``matcher.decide`` (bands, margin, versioned family, part evidence),
``matcher.classify`` (M1–M4), ``pipeline.build_wfn`` / ``apply_match``
(canonical WFN, re-validated CPE). This module *wraps*: it builds the
layered index from config, chooses the query, and maps the engine's
outcome to the record with the §4.2 confidence table. Nothing here
re-implements Dice or an M rule.

Query modes (``query_mode``):

``title``     Dice over the raw input; used on a record with no entities
              (a fresh PENDING record). ``lookup(None, None, title)``.
``entities``  pair → alias → Dice over ``vendor + product`` — the current
              component values — with the title kept as *evidence* for
              the part/family checks. This is "resolve again" (§4.5) after
              L2, and the mode for ``vendor_product_version`` inputs.
``both``      title first, entities when the title did not resolve: the
              exact call the old ``pipeline.process_title`` makes, used for
              the M1x parity gate over reader-extracted entities.
``auto``      ``entities`` when the record has vendor/product values,
              ``title`` otherwise.

Confidence table (§4.2): ``dict:pair`` 0.98 · ``dict:alias`` 0.95 ·
``dict:dice`` = score when ``auto``, ``min(score, 0.84)`` when ``flagged``,
``min(score, 0.79)`` when ``review`` — the band caps apply to pair/alias
hits too (a versioned family without its token in the input, or an
ambiguous part, is never resolved silently, §9). Part: ``dict:part`` 0.95
(pair under one part, or title evidence picked one), 0.84 when ambiguous;
``rule:firmware_suffix`` 0.95; ``rule:appliance→os`` 0.90; ``rule:default_part``
``a`` 0.70. Version: ``regex:title`` 0.90 (dotted/year/build/release) or
0.75 (bare number); absent → ``*``, ``rule:absent→any``, 1.0, note.

Every L0 pass persists the top-5 candidates (§11.11.1) and ``match``;
``state_reason``, not ``candidates``, says whether a record is ambiguous.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator

from cpegen.dictionary import (DEFAULT_RANGES, DEFAULT_SNAPSHOT, LayeredDictionary, LocalDictionary,
                               Lookup)
from cpegen.extractor import Extraction
from cpegen.matcher import MatchResult, PairResolution
from cpegen.pipeline import RowResult, apply_match, build_wfn
from cpegen.review_web import VERSION_PATTERNS
from cpegen.validator import validate_formatted_string
from cpegen.wfn import WFN, Logical, normalize_raw
from cpegen.matcher import classify

from . import yamlish
from .config import ACTIVE_COMPONENTS, ConfigError, Paths, Settings, Thresholds
from .dictionaries import CustomDictionaryError, load_custom, load_custom_schema
from .jobs import BudgetExceeded, JobStore
from .records import RecordStore, utc_now
from .tracker import Tracker, TransitionRefused

QUERY_MODES = ("auto", "title", "entities", "both")
PROPOSAL_SOURCES = ("agent-", "search-heuristic", "human:")
CONF_PAIR = 0.98
CONF_ALIAS = 0.95
CONF_FLAGGED_CAP = 0.84
CONF_REVIEW_CAP = 0.79
CONF_PART_DICT = 0.95
CONF_PART_AMBIGUOUS = 0.84
CONF_PART_FIRMWARE = 0.95
CONF_PART_APPLIANCE = 0.90
CONF_PART_DEFAULT = 0.70
CONF_VERSION_PATTERN = 0.90
CONF_VERSION_BARE = 0.75
# Title tokens that say "this names an operating system / appliance
# firmware" when the dictionary offers no part evidence (§9, appliance
# rule). Token-level, lowercase; deliberately short — a wrong ``o`` is
# as bad as a wrong ``a``.
OS_EVIDENCE_TOKENS = frozenset({"firmware", "fw", "appliance", "firewall", "rtos", "bios",
                                "kernel", "os", "operating"})
_TOKEN = re.compile(r"[a-z0-9]+")


class ResolveError(ValueError):
    """The index cannot be built, or the record cannot be resolved as asked."""


def unescape(value: str | None) -> str:
    """Dictionary component → raw WFN value (drop CPE backslash escaping).
    Mirrors ``matcher.unescape_cpe_value``, which is not on the frozen
    surface list; one line, no logic."""
    return (value or "").replace("\\", "")


# ------------------------------------------------------------------ index

@dataclass
class Index:
    """The lookup index of §3.2 for one origin: a :class:`LayeredDictionary`
    (always — ``dictionary_source`` is stamped even with no custom layer)
    plus the per-layer access the non-default query modes need."""

    layered: LayeredDictionary
    description: str = "in-memory"

    @classmethod
    def from_layers(cls, base: LocalDictionary, motherhacker: LocalDictionary | None = None,
                    origin: LocalDictionary | None = None, origin_name: str = "",
                    description: str = "in-memory") -> "Index":
        return cls(LayeredDictionary(base, motherhacker=motherhacker, origin=origin,
                                     origin_name=origin_name), description)

    def layers(self) -> Iterator[tuple[str, Any]]:
        """``nvd → motherhacker → <origin>`` — the frozen order of
        ``LayeredDictionary._layers`` over its public attributes."""
        L = self.layered
        yield "nvd", L.base
        if L.motherhacker is not None:
            yield "motherhacker", L.motherhacker
        if L.origin is not None:
            yield L.origin_name, L.origin

    def lookup(self, vendor: str | None, product: str | None, title: str,
               query_mode: str) -> Lookup:
        """``both`` is exactly ``LayeredDictionary.lookup`` (the old
        pipeline's call). ``title`` / ``entities`` pass ``query_mode`` to each
        ``LocalDictionary.lookup`` in the same layer order with the same
        "first layer with candidates answers" rule."""
        if query_mode == "both":
            return self.layered.lookup(vendor, product, title=title)
        if query_mode not in ("title", "entities"):
            raise ResolveError(f"query_mode must be one of {QUERY_MODES[1:]}, got {query_mode!r}")
        first: Lookup | None = None
        for name, layer in self.layers():
            if query_mode == "title":
                lk = layer.lookup(None, None, title=title, query_mode="title")
            else:
                lk = layer.lookup(vendor, product, title=title, query_mode="entities")
            if first is None:
                first = lk
            if lk.candidates:
                lk.dictionary_source = name
                return lk
        assert first is not None
        first.dictionary_source = ""
        return first

    def has_cpe(self, cpe: str) -> bool:
        for _, layer in self.layers():
            for entries in getattr(layer, "by_pair", {}).values():
                if any(e.cpe_name == cpe for e in entries):
                    return True
        return False


@dataclass
class IndexLoader:
    """Builds :class:`Index` objects from ``config/providers.yml → index``:
    the official snapshot (``index.official_snapshot`` + ``index.ranges``,
    via the frozen ``LocalDictionary.load``) and the custom JSONL files
    (``index.custom`` via :mod:`cpeops.dictionaries`, same ``from_entries``
    machinery). Loaded once, lazily; one :class:`Index` per origin (the
    custom file whose origin matches becomes the ``<origin>`` layer)."""

    paths: Paths
    settings: Settings
    on_step: Callable[[str], None] | None = None
    base: LocalDictionary | None = None
    customs: dict[str, LocalDictionary] = field(default_factory=dict)
    description: str = ""
    _loaded: bool = False
    _cache: dict[str, Index] = field(default_factory=dict)

    @property
    def loaded(self) -> bool:
        return self._loaded

    def snapshot_path(self) -> Path:
        p = self.settings.official_snapshot(self.paths)
        return p if p is not None else self.paths.under_data(DEFAULT_SNAPSHOT)

    def ranges_path(self) -> Path | None:
        value = self.settings.section("index").get("ranges")
        if not value:
            p = self.paths.under_data(DEFAULT_RANGES)
            return p if p.is_file() else None
        return self.paths.under_data(str(value))

    def load(self) -> None:
        if self._loaded:
            return
        if self.base is None:
            snapshot = self.snapshot_path()
            if not snapshot.is_file():
                raise ResolveError(f"official snapshot not found: {snapshot} "
                                   "(index.official_snapshot in providers.yml; build it with cpegen dict --build)")
            if self.on_step:
                self.on_step("loading index")
            self.base = LocalDictionary.load(snapshot, ranges_path=self.ranges_path())
            self.description = f"{snapshot} ({self.base.size} entries, {len(self.base.index)} pairs)"
        if not self.customs:
            schema = load_custom_schema(self.paths.custom_schema)
            for path in self.settings.custom_dictionaries(self.paths):
                if not path.is_file():
                    continue
                try:
                    custom = load_custom(path, schema)
                except CustomDictionaryError as exc:
                    raise ResolveError(str(exc))
                self.customs[custom.origin] = custom.layer()
        self._loaded = True

    def for_origin(self, origin: str | None) -> Index:
        self.load()
        key = origin or ""
        idx = self._cache.get(key)
        if idx is None:
            assert self.base is not None
            mh = self.customs.get("motherhacker")
            og = self.customs.get(key) if key and key != "motherhacker" else None
            idx = Index.from_layers(self.base, mh, og, key if og is not None else "",
                                    description=self.description)
            self._cache[key] = idx
        return idx


# --------------------------------------------------------------- helpers

_KIND_RANK = {label: i for i, (label, _) in enumerate(VERSION_PATTERNS)}   # dotted < year < build < release < bare


def version_from_input(text: str) -> tuple[str | None, str | None]:
    """The version token of the input, by ``review_web.VERSION_PATTERNS``:
    the most specific kind wins (dotted > year > build > release > bare),
    then the earliest occurrence — so ``FortiGate 60F fw 7.2`` yields
    ``7.2``, not the model number ``60f``. ``(None, None)`` when the input
    carries no version. Deterministic, input-only (§9)."""
    best: tuple[int, int, str, str] | None = None
    for pos, tok in enumerate((text or "").split()):
        word = tok.strip().strip("()[],;:")
        if not word or not any(ch.isdigit() for ch in word):
            continue
        for label, rx in VERSION_PATTERNS:
            if rx.match(word):
                key = (_KIND_RANK[label], pos, normalize_raw(word), label)
                if best is None or key[:2] < best[:2]:
                    best = key
                break
    if best is None:
        return None, None
    return best[2], best[3]


def version_kind(value: str) -> str | None:
    for label, rx in VERSION_PATTERNS:
        if rx.match(value):
            return label
    return None


def os_evidence(title: str) -> bool:
    return bool(set(_TOKEN.findall((title or "").lower())) & OS_EVIDENCE_TOKENS)


def is_proposal_source(source: str | None) -> bool:
    return bool(source) and str(source).startswith(PROPOSAL_SOURCES)


def entity_values(record: dict[str, Any]) -> tuple[str | None, str | None]:
    v = (record.get("vendor") or {}).get("value")
    p = (record.get("product") or {}).get("value")
    return (v or None), (p or None)


def has_proposal(record: dict[str, Any]) -> bool:
    """Does the record carry a model / search / human proposal for vendor
    or product (something L0 must not overwrite unless it accepts)?"""
    return any(is_proposal_source((record.get(n) or {}).get("source")) for n in ("vendor", "product"))


def parse_vpv(text: str) -> tuple[str | None, str | None, str | None]:
    parts = [p.strip() for p in text.split("/")]
    vendor = parts[0] if parts and parts[0] else None
    product = parts[1] if len(parts) > 1 and parts[1] else None
    version = parts[2] if len(parts) > 2 and parts[2] else None
    return vendor, product, version


def title_alias(paths: Paths, record: dict[str, Any]) -> dict[str, str] | None:
    """A validated title alias from ``data/aliases.yml`` (§6.5) whose
    normalized form equals the record's: its pair feeds the ``entities``
    query. The alias is a *lookup key*; the sources written are still the
    dictionary's (``dict:*``) — the pair must exist in a layer."""
    path = paths.aliases_yml
    if not path.is_file():
        return None
    try:
        data = yamlish.load(path)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    normalized = record.get("normalized") or ""
    for entry in data.get("titles") or []:
        if not isinstance(entry, dict):
            continue
        alias = str(entry.get("alias") or "").lower()
        if alias and re.sub(r"[^a-z0-9]+", "", alias) == normalized and entry.get("vendor") and entry.get("product"):
            return {"vendor": str(entry["vendor"]), "product": str(entry["product"]),
                    "part": str(entry.get("part") or "")}
    return None


def set_component(record: dict[str, Any], name: str, value: str | None, source: str | None,
                  confidence: float, *, note: str | None = None,
                  evidence: list[dict[str, Any]] | None = None,
                  now: datetime | None = None) -> None:
    """Write a component; the previous (value, source) goes to
    ``history[]`` when it existed and differs (§4.5 provenance)."""
    comp = record.setdefault(name, {"value": None, "source": None, "confidence": 0.0, "evidence": None})
    if (comp.get("value") is not None or comp.get("source")) and \
            (comp.get("value"), comp.get("source")) != (value, source):
        comp.setdefault("history", []).append({
            "value": comp.get("value"), "source": comp.get("source"),
            "confidence": float(comp.get("confidence") or 0.0),
            "evidence": comp.get("evidence"), "at": utc_now(now)})
    comp["value"] = value
    comp["source"] = source
    comp["confidence"] = round(float(confidence), 2)
    comp["evidence"] = evidence
    comp["note"] = note


def top_candidates(resolution: PairResolution | None, n: int = 5) -> list[dict[str, Any]]:
    if resolution is None:
        return []
    out = []
    for c in resolution.candidates[:n]:
        if c.part not in ("a", "o", "h"):
            continue
        out.append({"vendor": unescape(c.vendor), "product": unescape(c.product), "part": c.part,
                    "score": round(float(c.score), 4), "cpes": int(c.cpes), "deprecated": bool(c.deprecated)})
    return out


# ---------------------------------------------------------------- L0 pass

@dataclass
class L0Outcome:
    input_id: str
    query_mode: str
    accepted: bool = False
    lookup_source: str = ""
    dictionary_source: str = ""
    decision: str = ""
    rule: str | None = None
    cpe: str | None = None
    state_before: str = ""
    state_after: str = ""
    reason: str | None = None
    job_id: str | None = None
    note: str = ""

    @property
    def resolved(self) -> bool:
        return self.state_after == "RESOLVED"


def _wfn_from_winner(res: PairResolution, version: str | None) -> WFN:
    w = res.winner
    assert w is not None
    return WFN(part=w.part if w.part in ("a", "o", "h") else "a",
               vendor=unescape(w.vendor), product=unescape(w.product),
               version=normalize_raw(version) if version else Logical.ANY)


def resolve_record(record: dict[str, Any], index: Index, thresholds: Thresholds, *,
                   query_mode: str = "auto", alias: dict[str, str] | None = None,
                   now: datetime | None = None) -> tuple[L0Outcome, RowResult | None]:
    """One L0 pass over ``record`` (mutated in place: components, ``cpe``,
    ``match``, ``candidates``). No state change, no save — the runner does
    that. Returns the outcome and the ``RowResult`` the frozen
    ``apply_match`` produced (what ``cpeops export --results`` writes)."""
    if query_mode not in QUERY_MODES:
        raise ResolveError(f"query_mode must be one of {QUERY_MODES}, got {query_mode!r}")
    kind = record.get("input_kind") or "title"
    text = record.get("input") or ""
    if kind == "cve":
        raise ResolveError(f"{record['input_id']}: input_kind cve is not resolvable (no session covers it)")

    # --- entities and title ------------------------------------------------
    vendor, product = entity_values(record)
    supplied_version: str | None = None
    if kind == "vendor_product_version":
        v, p, ver = parse_vpv(text)
        vendor, product = vendor or v, product or p
        supplied_version = ver
        title = ""
    else:
        title = text
        vcomp = record.get("version") or {}
        if vcomp.get("value") not in (None, "*") and vcomp.get("source") not in ("regex:title", "rule:absent→any"):
            supplied_version = str(vcomp["value"])
    if alias and not (vendor and product):
        vendor, product = alias.get("vendor") or vendor, alias.get("product") or product
    mode = query_mode
    if mode == "auto":
        mode = "entities" if (vendor and product) else "title"
    if mode == "entities" and not (vendor or product):
        raise ResolveError(f"{record['input_id']}: query_mode entities needs vendor/product values")
    if mode in ("title", "both") and not title:
        raise ResolveError(f"{record['input_id']}: query_mode {mode} needs a title input")

    # --- version: only from the input (§9) --------------------------------
    version_value, vkind = None, None
    if kind == "vendor_product_version":
        if supplied_version:
            version_value, vkind = normalize_raw(supplied_version), version_kind(supplied_version) or "bare"
    else:
        # A version supplied with the input (a reader column, §11.12.9) is
        # kept only when it occurs verbatim in the input — modulo the
        # ``normalize_raw`` space→underscore the old pipeline applied.
        if supplied_version and supplied_version.replace("_", " ").lower() in text.lower():
            version_value, vkind = normalize_raw(supplied_version), version_kind(supplied_version) or "bare"
        else:
            version_value, vkind = version_from_input(text)
    version_conf = CONF_VERSION_PATTERN if vkind and vkind != "bare" else CONF_VERSION_BARE

    # --- lookup + classify through the frozen engine -----------------------
    outcome = L0Outcome(record["input_id"], mode, state_before=record.get("state") or "")
    lk = index.lookup(vendor, product, title, mode)
    res = lk.resolution
    winner = res.winner if res is not None else None
    accepted = lk.source in ("pair", "alias") or bool(res is not None and res.accepted and winner is not None)
    proposal = has_proposal(record)
    # The review band is written too (§4.2: dict:dice capped at 0.79, record
    # UNRESOLVED ambiguous with the candidates) — unless a proposal exists,
    # which L0 only replaces when it accepts (§4.5).
    writes_dict = winner is not None and (accepted or (res.decision == "review" and not proposal))
    outcome.accepted, outcome.lookup_source = accepted, lk.source
    outcome.dictionary_source = lk.dictionary_source
    outcome.decision = res.decision if res is not None else ""

    ext_update = (record.get("update") or {}).get("value")
    ext_target = (record.get("target_sw") or {}).get("value")
    wfn: WFN | None = None
    if vendor or product:
        wfn = build_wfn(Extraction(title=title, vendor=vendor, product=product, version=version_value,
                                   update=ext_update, target_sw=ext_target))
    elif writes_dict and res is not None:
        wfn = _wfn_from_winner(res, version_value)

    row: RowResult | None = None
    match: MatchResult | None = None
    if wfn is not None:
        bound = wfn.bind()
        row = RowResult(title=title or text, vendor=vendor or "", product=product or "",
                        version=version_value or "", update=ext_update or "", target_sw=ext_target or "",
                        cpe=bound if validate_formatted_string(bound).ok else "", valid=True)
        match = classify(wfn, lk.candidates, title=title or text, resolution=res, ranges=lk.ranges)
        apply_match(row, match, wfn, lk)
        row.valid = bool(row.cpe)

    # --- map to components (§4.2) -------------------------------------------
    dict_src = lk.dictionary_source or ""
    if writes_dict and res is not None and winner is not None:
        if lk.source == "pair":
            src, conf = "dict:pair", CONF_PAIR
        elif lk.source == "alias":
            src, conf = "dict:alias", CONF_ALIAS
        else:
            src, conf = "dict:dice", float(res.score)
        note = None
        if res.decision == "flagged":
            conf, note = min(conf, CONF_FLAGGED_CAP), "flagged: " + ";".join(res.review_reasons)
        elif res.decision == "review":
            conf, note = min(conf, CONF_REVIEW_CAP), "review: " + ";".join(res.review_reasons)
        elif res.review_reasons:
            note = ";".join(res.review_reasons)
        set_component(record, "vendor", unescape(winner.vendor), src, conf, note=note, now=now)
        set_component(record, "product", unescape(winner.product), src, conf, note=note, now=now)
        parts = sorted({c.part for c in res.candidates if c.key == winner.key and c.part in ("a", "o", "h")})
        part_value = winner.part if winner.part in ("a", "o", "h") else "a"
        if match is not None and match.part in ("a", "o", "h"):
            part_value = match.part
        if res.part_ambiguous:
            set_component(record, "part", part_value, "dict:part", CONF_PART_AMBIGUOUS,
                          note=f"part ambiguous in the dictionary ({'/'.join(parts)}); highest-volume part kept", now=now)
        else:
            set_component(record, "part", part_value, "dict:part", CONF_PART_DICT,
                          note=None if len(parts) <= 1 else f"title evidence chose {part_value} among {'/'.join(parts)}",
                          now=now)
    else:
        # Not accepted: keep whatever proposal exists (L2 / reader / human);
        # never write dictionary values the engine did not accept.
        _write_part_rules(record, product, title, now)

    # version (always from the input)
    if version_value:
        set_component(record, "version", version_value, "regex:title", version_conf,
                      note=None if supplied_version is None else "supplied with the input, verified verbatim in it",
                      now=now)
    else:
        set_component(record, "version", "*", "rule:absent→any", 1.0, note="version absent in input", now=now)

    # match + candidates + cpe
    rule = match.rule if match is not None else None
    vsrc = match.version_source if match is not None else ""
    if rule == "M1B":
        if vsrc == "range":
            rule = "M1B-range"
        elif vsrc in ("", "outside") and version_value:
            vsrc = "new"
    if match is not None or res is not None:
        record["match"] = {
            "rule": rule, "dictionary_source": dict_src, "version_source": vsrc,
            "dice": round(float(res.score), 4) if winner is not None else None,
            "margin": round(float(res.margin), 4) if winner is not None else None,
            "decision": res.decision if winner is not None else None,
            "matched_cpe": match.matched_cpe if match is not None else None,
            "similarity": round(float(match.similarity), 4) if match is not None else None,
            "lookup_source": lk.source or "",
            "review_reason": (row.review_reason if row is not None else (res.reason if res is not None else "")) or "",
            "query_mode": mode,
            "deprecated": bool(row.deprecated) if row is not None else False,
        }
    else:
        record["match"] = None
    record["candidates"] = top_candidates(res)
    record["cpe"] = bound_cpe(record)
    outcome.rule, outcome.cpe = rule, record.get("cpe")
    return outcome, row


def bound_cpe(record: dict[str, Any]) -> str | None:
    """The CPE the record's own components bind to — ``cpegen.wfn`` binds,
    ``cpegen.validator`` decides; ``None`` when vendor/product are missing
    or the string fails the ABNF (a model never writes this field)."""
    def val(name: str):
        v = (record.get(name) or {}).get("value")
        if v is None or v == "":
            return Logical.ANY
        if v == "*":
            return Logical.ANY
        if v == "-":
            return Logical.NA
        return str(v)
    vendor, product = entity_values(record)
    if not (vendor and product):
        return None
    part = (record.get("part") or {}).get("value")
    wfn = WFN(part=part if part in ("a", "o", "h") else "a", vendor=vendor, product=product,
              version=val("version"), update=val("update"), edition=val("edition"),
              language=val("language"), sw_edition=val("sw_edition"), target_sw=val("target_sw"),
              target_hw=val("target_hw"), other=val("other"))
    try:
        cpe = wfn.bind()
    except (TypeError, ValueError):
        return None
    return cpe if validate_formatted_string(cpe).ok else None


def _write_part_rules(record: dict[str, Any], product: str | None, title: str,
                      now: datetime | None) -> None:
    """Part without dictionary evidence (§4.2, §9): ``_firmware`` suffix,
    OS/appliance tokens in the input, else the unevidenced default ``a`` at
    0.70 — the default only when a vendor/product proposal exists (a
    record with nothing found keeps ``part`` empty so L2 can be asked)."""
    comp = record.get("part") or {}
    if product and product.endswith("_firmware"):
        set_component(record, "part", "o", "rule:firmware_suffix", CONF_PART_FIRMWARE,
                      note="product ends in _firmware", now=now)
        return
    if os_evidence(title):
        if comp.get("value") == "o" and is_proposal_source(comp.get("source")) and \
                float(comp.get("confidence") or 0) >= CONF_PART_APPLIANCE:
            return                                  # the proposal already says o with more confidence
        set_component(record, "part", "o", "rule:appliance→os", CONF_PART_APPLIANCE,
                      note="operating-system / appliance evidence in the input", now=now)
        return
    if comp.get("value") is not None:
        return                                      # keep the proposal's part
    vendor, product_value = entity_values(record)
    if vendor and product_value:
        set_component(record, "part", "a", "rule:default_part", CONF_PART_DEFAULT,
                      note="no part evidence; default a (below threshold)", now=now)


# ----------------------------------------------------------------- runner

@dataclass
class L0Runner:
    """L0 as a stage: one job per pass (stage ``l0``, zero tokens, steps
    ``loading index`` → ``matching`` → ``saving record``), state through the
    tracker only (§7):

    RESOLVED      the guard passes (thresholds, valid CPE, version from the
                  dictionary/range or ``*``);
    UNRESOLVED    ``ambiguous`` (flagged/review band, candidates listed) or
                  ``no_candidate`` (nothing found, nothing proposed);
    untouched     values exist (a proposal, or a pair whose version is
                  new) but the guard fails — the record waits for
                  generation (session 5) or a human.

    Runs on PENDING; UNRESOLVED / UNVERIFIED / RESOLVED are reopened first
    when ``reopen`` is set (``reopen_dictionary_refresh``)."""

    paths: Paths
    store: RecordStore
    tracker: Tracker
    jobs: JobStore
    loader: IndexLoader
    thresholds: Thresholds
    trigger: dict[str, Any] = field(default_factory=lambda: {"kind": "human", "identity": None})
    clock: Callable[[], datetime] | None = None

    def _now(self) -> datetime | None:
        return self.clock() if self.clock else None

    def resolve(self, record: dict[str, Any], *, query_mode: str = "auto",
                reopen: bool = False, reopen_reason: str = "reopen_dictionary_refresh") -> L0Outcome:
        state = record.get("state")
        if state in ("RESOLVED", "UNRESOLVED", "UNVERIFIED"):
            # UNVERIFIED joined the reopenable states in session 4a
            # (§11.13.2): a proposal without verified evidence must be able
            # to go back through L0 after a dictionary refresh or new L1/L2
            # evidence, exactly like an UNRESOLVED record.
            if not reopen:
                raise TransitionRefused(f"{record['input_id']}: L0 runs on PENDING records; "
                                        f"{state} needs --reopen")
            self.tracker.transition(record, "PENDING", actor="pipeline", reason=reopen_reason,
                                    ctx={"reopen": True}, now=self._now())
        elif state != "PENDING":
            raise TransitionRefused(f"{record['input_id']}: L0 runs on PENDING records, not {state}")

        job = self.jobs.create(record, "l0", None, trigger=dict(self.trigger), now=self._now())
        try:
            job.start(now=self._now())
        except BudgetExceeded as exc:              # cannot happen for l0; kept for the record
            raise ResolveError(str(exc))
        try:
            if not self.loader.loaded:
                job.step("loading index", now=self._now())
            index = self.loader.for_origin(record.get("origin"))
            job.step("matching", now=self._now())
            alias = title_alias(self.paths, record)
            outcome, _ = resolve_record(record, index, self.thresholds, query_mode=query_mode,
                                        alias=alias, now=self._now())
            job.step("saving record", now=self._now())
            self.store.save(record, now=self._now())
            self._settle(record, outcome)
        except Exception as exc:
            job.close("failed", error=f"{exc.__class__.__name__}: {exc}"[:600], now=self._now())
            raise
        job.close("done", now=self._now())
        outcome.job_id = job.id
        outcome.state_after = record.get("state") or ""
        outcome.reason = record.get("state_reason")
        return outcome

    def _settle(self, record: dict[str, Any], outcome: L0Outcome) -> None:
        machine = self.tracker.machine
        complete = all((record.get(n) or {}).get("value") is not None for n in ACTIVE_COMPONENTS)
        if complete:
            check = machine.guard("PENDING", "RESOLVED", "pipeline", record,
                                  {"thresholds": self.thresholds, "at": utc_now(self._now())})
            if check.ok:
                self.tracker.transition(record, "RESOLVED", actor="pipeline", now=self._now())
                return
            outcome.note = "; ".join(check.failures)
        proposal = has_proposal(record)
        if outcome.decision in ("flagged", "review") and not proposal:
            self.tracker.transition(record, "UNRESOLVED", actor="pipeline", reason="ambiguous", now=self._now())
            return
        vendor, product = entity_values(record)
        if not (vendor and product) and not proposal:
            self.tracker.transition(record, "UNRESOLVED", actor="pipeline", reason="no_candidate", now=self._now())
            return
        # values exist but the guard fails (proposal kept, or version new): stays PENDING
        if not outcome.note:
            outcome.note = "below threshold; proposal kept" if has_proposal(record) else "pair known, version new"


def build_loader(paths: Paths, settings: Settings, on_step: Callable[[str], None] | None = None) -> IndexLoader:
    return IndexLoader(paths, settings, on_step=on_step)


__all__ = ["Index", "IndexLoader", "L0Outcome", "L0Runner", "QUERY_MODES", "ResolveError",
           "build_loader", "resolve_record", "version_from_input", "set_component", "top_candidates"]
