"""cpeops.generate -- case selection and CPE proposal (D-21, session 6, ARCHITECTURE.md 11.15).

Session 6a closed the design (docs/session-6b-contract.md); this module
implements it with no further decisions. Three cases, decided from the
record's own component sources -- never from ``match.rule`` (6a measured
that 93/103 live records carry ``match.rule: null`` while their
components are perfectly usable, contract 5.1):

A  pair known (dict/alias sources), version not in the dictionary
   (``match.version_source == "new"``) -- deterministic, no model call.
B  vendor known in the snapshot (exact key, alias resolution, or the
   token-span vendor_variant containment check) -- one model call for
   product.
C  vendor unknown -- two model calls, vendor then product.

``propose`` and ``score`` (cpeops.rubric) are pure over a record dict
plus an index (contract 12.9): no RecordStore, no Tracker, no jobs
ledger. ``run`` is the only stateful entry point.

TODO(6b-ambiguity): the contract's ``propose(record, decision, index, *,
provider=None, job=None, now=None)`` signature carries no ``paths``/
fetcher, so the "sources" data block for generate-b/generate-c (5.4) is
built from evidence already attached to the record's own components
(``vendor.evidence`` / ``product.evidence`` / ``candidates[]``) rather
than a fresh L1-cache read or a live fetch -- the narrowest reading that
keeps ``propose`` self-contained. A live L1/fetch-backed sources block
would need the signature extended with a paths/fetcher argument, which
is a design decision left for the next session.

TODO(6b-ambiguity): retries for generate-b/generate-c are the caller's
responsibility (re-invoke ``run`` on a reopened record), not an internal
retry loop -- ``propose``'s signature has no retry count. This mirrors
how case A "not_generatable" already works: one attempt, and the caller
decides whether to retry.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from cpegen.dictionary.index import _dict_key
from cpegen.matcher import clean, dice
from cpegen.validator import validate_formatted_string
from cpegen.wfn import WFN, Logical, bind_component, normalize_raw, split_formatted_string

from .jobs import Job, JobStore
from .providers import Provider, ProviderReply
from .records import utc_now
from .resolve import Index, bound_cpe, entity_values, unescape
from .schema import validate as schema_validate
from .tracker import Tracker

CASES = ("A", "B", "C")
DICT_SOURCES = ("dict:pair", "dict:alias", "dict:dice", "dict:part", "alias")
GENERATE_STAGE = "generate"
_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _settled_source(source: "str | None") -> bool:
    """F-44 (S-12/F11.3): a dictionary source or a human verdict are both
    *settled* -- a human who edited vendor/product (F-41: Save edit &
    reopen) has the same standing as the dictionary for the case-A test
    and must never be second-guessed by a generation agent (I-7 spirit:
    a human decided, that is not case B/C's job to override)."""
    source = source or ""
    return source in DICT_SOURCES or source.startswith("human:")


def _pair_has_new_version(vendor: str, product: str, version: "str | None", index: Index) -> bool:
    """F-44 (S-12/F11.3): is ``(vendor, product)`` a known dictionary pair
    none of whose entries carry ``version``? The dict-sourced case-A test
    trusts ``record.match.version_source`` (recomputed by every L0 pass),
    but a human edit (F-41: Save edit & reopen -> PENDING) never re-runs
    L0 -- ``match`` is left over from before the edit, so trusting it
    would either miss case A or let a stale ambiguous match block it.
    This checks the same fact live against the index instead, the same
    read ``GET /api/pair`` (F-39) uses (``entries_for_pair``, no engine
    change)."""
    if not version or version in ("*", "-"):
        return False
    bv, bp = _dict_key(vendor), _dict_key(product)
    found = False
    for _, layer in index.layers():
        fn = getattr(layer, "entries_for_pair", None)
        if fn is None:
            continue
        for entry in fn(bv, bp):
            found = True
            comps = split_formatted_string(entry.cpe_name)
            if len(comps) == 13 and comps[5] == version:
                return False   # this exact version is already in the dictionary
    return found
_SEP_CHARS = ("_", "-", ".")


class GenerateError(ValueError):
    """A record cannot be generated as asked -- nothing was written."""


@dataclass(frozen=True)
class CaseDecision:
    case: "str | None"                     # "A" | "B" | "C" | None (nothing to generate)
    reason: str                            # one line, goes into the rubric evidence
    vendor_variant: "str | None" = None    # existing vendor that demoted C -> B


# --------------------------------------------------------------- case_for

def _vendor_key_known(vendor: str, index: Index) -> bool:
    """Exact snapshot vendor key (any layer), or a non-empty
    :meth:`VendorAliases.resolve` -- contract 5.1's "vendor value
    resolves to an existing snapshot vendor key"."""
    try:
        bound = bind_component(normalize_raw(vendor))
    except (TypeError, ValueError):
        bound = vendor
    for _, layer in index.layers():
        reps = getattr(layer, "vendor_reps", {})
        if bound in reps or vendor in reps:
            return True
        aliases = getattr(layer, "aliases", None)
        if aliases is not None and aliases.resolve(vendor):
            return True
    return False


def _token_spans(tokens: list[str]) -> list[list[str]]:
    """Every contiguous span of ``tokens``, longest first then leftmost
    (contract 5.2)."""
    n = len(tokens)
    out: list[list[str]] = []
    for length in range(n, 0, -1):
        for start in range(0, n - length + 1):
            out.append(tokens[start:start + length])
    return out


def vendor_variant(vendor: str, index: Index) -> "str | None":
    """Token-span containment (contract 5.2, replacing the Dice > 0.70
    rule 6a measured to be wrong in both directions): an existing
    snapshot vendor key whose ``clean()`` form equals the ``clean()`` of
    a contiguous token span of ``vendor``. ``None`` when no span matches
    an existing vendor other than ``vendor`` itself."""
    tokens = _TOKEN_RE.findall((vendor or "").lower())
    if not tokens:
        return None
    existing: dict[str, str] = {}
    for _, layer in index.layers():
        for key in getattr(layer, "vendor_reps", {}):
            raw = unescape(key)
            cleaned = clean(raw)
            if cleaned not in existing:
                existing[cleaned] = raw
    self_key = clean(vendor or "")
    for span in _token_spans(tokens):
        candidate = clean("".join(span))
        hit = existing.get(candidate)
        if hit and clean(hit) != self_key:
            return hit
    return None


def case_for(record: dict[str, Any], index: Index) -> CaseDecision:
    """Contract 5.1: derived from component sources, never from
    ``match.rule`` (reported in the rubric evidence, not decisive)."""
    vendor, product = entity_values(record)
    match = record.get("match") or {}
    rule = match.get("rule")
    if not vendor or not product:
        return CaseDecision(None, "no vendor/product value")
    vsrc = str((record.get("vendor") or {}).get("source") or "")
    psrc = str((record.get("product") or {}).get("source") or "")
    version_source = match.get("version_source") or ""
    if _settled_source(vsrc) and _settled_source(psrc) and version_source == "new":
        return CaseDecision("A", f"dict pair, version_source=new (rule={rule})")
    if (vsrc.startswith("human:") or psrc.startswith("human:")) and _settled_source(vsrc) and _settled_source(psrc):
        # F-44: a human edit never re-runs L0, so `match` above can be
        # stale (or simply absent the "new" version_source a fresh
        # resolve would have found) -- checked live against the index
        # instead, only for the human-edited path (the dict-only path
        # above is unchanged, calibrated behaviour, D-21).
        version = (record.get("version") or {}).get("value")
        if _pair_has_new_version(vendor, product, version, index):
            return CaseDecision("A", f"human-fixed pair, new version (rule={rule})")
    if _vendor_key_known(vendor, index):
        return CaseDecision("B", f"vendor {vendor!r} known in the snapshot (rule={rule})")
    variant = vendor_variant(vendor, index)
    if variant is not None:
        return CaseDecision("B", f"vendor variant of existing {variant!r} (token-span containment)",
                            vendor_variant=variant)
    return CaseDecision("C", f"vendor {vendor!r} not in the snapshot (rule={rule})")


# ------------------------------------------------------ vendor catalogue

def _canonical_vendor_keys(vendor: str, index: Index) -> set[str]:
    try:
        bound = bind_component(normalize_raw(vendor))
    except (TypeError, ValueError):
        bound = vendor
    keys = {bound, vendor}
    for _, layer in index.layers():
        aliases = getattr(layer, "aliases", None)
        if aliases is not None:
            keys.update(aliases.resolve(vendor))
    return keys


def _vendor_products(vendor: str, index: Index) -> dict[str, int]:
    """Every distinct product of ``vendor``'s whole catalogue (all
    layers, all canonical spellings), unescaped -> CPE count for that
    (vendor, product) pair."""
    keys = _canonical_vendor_keys(vendor, index)
    out: dict[str, int] = {}
    for _, layer in index.layers():
        reps = getattr(layer, "vendor_reps", {})
        by_pair = getattr(layer, "by_pair", {})
        for vkey in keys:
            for entry in reps.get(vkey, []):
                comps = split_formatted_string(entry.cpe_name)
                if len(comps) != 13:
                    continue
                product_escaped = comps[4]
                product_raw = unescape(product_escaped)
                count = len(by_pair.get((vkey, product_escaped), []))
                if count > out.get(product_raw, -1):
                    out[product_raw] = count
    return out


def vendor_products_sample(vendor: str, title: str, index: Index, k: int = 20) -> list[str]:
    """Contract 5.4: deterministic, similarity-ranked (6a measured the
    count-ranked sample of ARCHITECTURE 4.6 to be noise -- mean best Dice
    0.30 vs 0.44 similarity-ranked over the 34 case-B gold answers).
    ``dice(clean(title), clean(product))`` desc, then CPE count desc,
    then the product key ascending."""
    products = _vendor_products(vendor, index)
    ct = clean(title or "")
    ranked = sorted(products.items(), key=lambda kv: (-dice(ct, clean(kv[0])), -kv[1], kv[0]))
    return [p for p, _ in ranked[:k]]


def separator_profile(vendor: str, index: Index) -> tuple[str, float]:
    """Contract 5.4: computed over the vendor's WHOLE catalogue, never
    the sample. Returns ``(dominant, share)`` where ``dominant`` is one
    of ``"_"``, ``"-"``, ``"."``, ``"none"`` and ``share`` is the
    fraction of distinct products using it."""
    products = _vendor_products(vendor, index)
    if not products:
        return "none", 0.0
    counts = {sep: 0 for sep in _SEP_CHARS}
    counts["none"] = 0
    for product in products:
        found = [s for s in _SEP_CHARS if s in product]
        if not found:
            counts["none"] += 1
        else:
            for s in found:
                counts[s] += 1
    total = len(products)
    dominant = max(counts, key=lambda k: (counts[k], k != "none"))
    return dominant, round(counts[dominant] / total, 4)


# --------------------------------------------------------- title_attributes

FRAGMENT_RE = re.compile(
    r'^(?P<module>[a-z0-9_]+(?:\.[a-z0-9_]+)*)'
    r'-(?P<line>\d+(?:\.\d+)+)'
    r'-(?P<lang>core|[a-z]{2}(?:_[a-z]{2})?)'
    r'(?:-(?P<arch>32|64|nu))?'
    r'(?:\s+(?P<build>\d+(?:\.\d+)+))?$')


def title_attributes(title: str) -> dict[str, str]:
    """Contract 5.6: packaging-fragment shapes (SAP-family titles, guide
    S-6 wishlist 6). UI pre-fill suggestions only -- the pipeline never
    writes these (see ``propose_case_a``, which touches only part/vendor/
    product/version)."""
    m = FRAGMENT_RE.match((title or "").strip().lower())
    if not m:
        return {}
    lang = m.group("lang")
    arch = m.group("arch")
    out: dict[str, str] = {}
    out["language"] = "*" if lang == "core" else lang.replace("_", "-")
    out["target_hw"] = {"32": "x86", "64": "x64"}.get(arch or "", "*")
    return out


# ------------------------------------------------------------------ propose

def _wfn_component(record: dict[str, Any], name: str) -> "str | Logical":
    v = (record.get(name) or {}).get("value")
    if v is None or v == "*":
        return Logical.ANY
    if v == "-":
        return Logical.NA
    return str(v)


def propose_case_a(record: dict[str, Any]) -> dict[str, Any]:
    """Contract 5.3: ``WFN(part, vendor, product, version)`` from the
    record's own components, bound and validated. No component source is
    rewritten; case A never produces RESOLVED (I-2, enforced by the
    caller through ``Tracker.transition`` -- this function never touches
    state). Refuses (I-3) when the version's source is not the input."""
    vsrc = str((record.get("version") or {}).get("source") or "")
    if not (vsrc == "regex:title" or vsrc == "rule:absent→any"):
        raise GenerateError(
            f"case A: version source {vsrc!r} is not the input (I-3): "
            "case A only ever proposes a version cited from the input")
    wfn = WFN(part=_wfn_component(record, "part") if _wfn_component(record, "part") in ("a", "o", "h") else "a",
              vendor=_wfn_component(record, "vendor"), product=_wfn_component(record, "product"),
              version=_wfn_component(record, "version"), update=_wfn_component(record, "update"),
              edition=_wfn_component(record, "edition"), language=_wfn_component(record, "language"),
              sw_edition=_wfn_component(record, "sw_edition"), target_sw=_wfn_component(record, "target_sw"),
              target_hw=_wfn_component(record, "target_hw"), other=_wfn_component(record, "other"))
    try:
        cpe = wfn.bind()
    except (TypeError, ValueError) as exc:
        raise GenerateError(f"case A: components do not bind to a valid CPE: {exc}") from exc
    result = validate_formatted_string(cpe)
    if not result.ok:
        raise GenerateError(f"case A: {cpe} fails the validator: {'; '.join(result.errors[:3])}")
    return {"case": "A", "cpe": cpe, "vendor_variant_blocked": None}


# ------------------------------------------------- generate-b / generate-c

ANSWER_SCHEMA_KEYS = ("component", "value", "confidence", "evidence")


def _record_evidence_sources(record: dict[str, Any], names: tuple[str, ...]) -> list[dict[str, Any]]:
    """Sources block (TODO(6b-ambiguity) above): evidence snippets already
    attached to the record's own components, as ``<<<SOURCE ...>>>``-style
    (url, snippet) pairs -- the only source of "readability text" that
    ``propose`` can reach without a paths/fetcher argument."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for name in names:
        for item in (record.get(name) or {}).get("evidence") or []:
            url = str(item.get("url") or "")
            snippet = str(item.get("snippet") or "")
            key = url + "\x00" + snippet
            if url and snippet and key not in seen:
                seen.add(key)
                out.append({"url": url, "snippet": snippet, "verified": bool(item.get("verified"))})
    return out


def _fixed_components_block(record: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for name in ("part", "vendor", "product", "version"):
        comp = record.get(name) or {}
        value = comp.get("value")
        if value is None:
            continue
        source = str(comp.get("source") or "")
        if name == "version":
            out[name] = f"{value} (from input)"
            continue
        if source.startswith(DICT_SOURCES + ("rule:", "regex:", "human:")):
            out[name] = f"{value} ({source})"
    return out


def _candidates_block(record: dict[str, Any], component: str) -> list[str]:
    out: list[str] = []
    comp = record.get(component) or {}
    if comp.get("value") is not None and str(comp.get("source") or "").startswith(("agent-", "search-heuristic")):
        out.append(f"{comp['value']} ({comp.get('source')}, may be wrong)")
    for cand in record.get("candidates") or []:
        value = cand.get(component)
        if value:
            out.append(f"{value} (index candidate, score {cand.get('score', 0):.2f}, may be wrong)")
    return out


def _build_prompt(record: dict[str, Any], component: str, index: Index,
                  fixed: dict[str, str], candidates: list[str], sample: list[str],
                  profile: tuple[str, float], sources: list[dict[str, Any]]) -> tuple[str, str]:
    system = (
        "You propose one CPE component value from the evidence given. "
        "Answer with exactly one JSON object matching the schema: "
        "{component, value, confidence, evidence, corrects_candidate?, justification?}. "
        "value must be lowercase dictionary form (a-z0-9._+~-) or null when the sources do "
        "not support an answer -- never guess. Every evidence item must be a verbatim "
        "substring of one of the sources given; code re-verifies this. Candidates marked "
        "'may be wrong' are not evidence: cite a source, not a candidate label (I-3/I-4)."
    )
    lines = [f"component: {component}", f"input: {json.dumps(record.get('input') or '', ensure_ascii=False)}",
             f"input_id: {record.get('input_id')}"]
    lines.append("fixed_components:" + ("" if fixed else " (none)"))
    for k, v in fixed.items():
        lines.append(f"  {k}: {v}")
    lines.append("candidates:" + ("" if candidates else " (none)"))
    for c in candidates:
        lines.append(f"  {component}: {c}")
    if sample:
        lines.append(f"vendor_products_sample: {', '.join(sample)}")
    dominant, share = profile
    lines.append(f"separator_profile: dominant={dominant!r} share={share}")
    lines.append("sources:")
    if not sources:
        lines.append("<<<SOURCE url=none status=unavailable>>>\n<<<END>>>")
    for s in sources:
        lines.append(f"<<<SOURCE url={s['url']} status=ok>>>\n{s['snippet']}\n<<<END>>>")
    lines.append("")
    lines.append(f'Answer with one JSON object for component "{component}".')
    return system, "\n".join(lines) + "\n"


def _answer_schema() -> dict[str, Any]:
    return {
        "type": "object", "additionalProperties": False,
        "required": list(ANSWER_SCHEMA_KEYS),
        "properties": {
            "component": {"enum": ["vendor", "product", "part", "update", "target_sw", "target_hw"]},
            "value": {"type": ["string", "null"], "pattern": "^[a-z0-9][a-z0-9._+~-]*$"},
            "confidence": {"type": "number", "minimum": 0, "maximum": 1},
            "evidence": {"type": "array", "items": {
                "type": "object", "additionalProperties": False, "required": ["url", "snippet"],
                "properties": {"url": {"type": "string"}, "snippet": {"type": "string", "minLength": 1},
                               "fetched_at": {"type": "string"}, "verified": {"type": "boolean"}}}},
            "corrects_candidate": {"type": "boolean"},
            "justification": {"type": ["string", "null"], "maxLength": 600},
        },
    }


def _ask_component(record: dict[str, Any], component: str, index: Index, provider: Provider, job: Job,
                   task_prefix: str, fixed: dict[str, str], candidate_names: tuple[str, ...],
                   now: "datetime | None" = None) -> tuple["str | None", list[dict[str, Any]], str]:
    """One call for ``component``. Returns ``(value, verified_evidence,
    source)`` -- ``value`` is ``None`` when the model returned nothing
    usable (null answer, transport/schema failure -- one attempt,
    TODO(6b-ambiguity) above)."""
    vendor_value = (record.get("vendor") or {}).get("value") or ""
    title = record.get("input") or ""
    candidates = _candidates_block(record, component)
    sample = vendor_products_sample(vendor_value, title, index) if vendor_value and component == "product" else []
    profile = separator_profile(vendor_value, index) if vendor_value else ("none", 0.0)
    sources = _record_evidence_sources(record, ("vendor", "product"))
    system, user = _build_prompt(record, component, index, fixed, candidates, sample, profile, sources)
    schema = _answer_schema()
    try:
        reply = provider.complete_json(system, user, schema, job=job,
                                       key=(record["input_id"], component))
    except Exception:
        return None, [], f"{task_prefix}:{provider.source}"
    source = f"{task_prefix}:{provider.source}"
    if not reply.ok or reply.json is None:
        return None, [], source
    value = reply.json.get("value")
    if value is None:
        return None, [], source
    verified_evidence = []
    fetched_texts = {s["url"]: s["snippet"] for s in sources}
    for item in reply.json.get("evidence") or []:
        url, snippet = str(item.get("url") or ""), str(item.get("snippet") or "")
        verified = bool(snippet) and snippet in fetched_texts.get(url, "")
        verified_evidence.append({"url": url, "snippet": snippet,
                                  "fetched_at": item.get("fetched_at") or utc_now(now), "verified": verified})
    return str(value), verified_evidence, source


def propose_case_b(record: dict[str, Any], decision: CaseDecision, index: Index, *,
                   provider: Provider, job: Job, now: "datetime | None" = None) -> "dict[str, Any] | None":
    """Contract 5.4: one call for product, task ``generate-b``. Returns
    ``None`` when the model returned nothing usable (caller writes
    nothing beyond the failed attempt and decides UNRESOLVED/stays) --
    F-44 (S-12/F11.3): "usable" includes evidence. An agent-sourced
    component with zero evidence entries fails the record schema
    (``allOf``: agent-* sources require ``evidence: {minItems: 1}``,
    ARCHITECTURE.md §6.1/I-4) and used to crash the write; a value with
    nothing behind it is exactly the "nothing usable" case, same as a
    null value. Also never overwrites an already human-settled product
    (F-41; case_for should already have routed this to A, but a human
    verdict is not this function's to second-guess, I-7)."""
    if str((record.get("product") or {}).get("source") or "").startswith("human:"):
        return None
    fixed = _fixed_components_block(record)
    value, evidence, source = _ask_component(record, "product", index, provider, job, "agent-gen-b",
                                             fixed, ("product",), now=now)
    if value is None or not evidence:
        return None
    value = normalize_raw(value)
    part = _wfn_component(record, "part")
    wfn = WFN(part=part if part in ("a", "o", "h") else "a", vendor=_wfn_component(record, "vendor"),
              product=value, version=_wfn_component(record, "version"))
    try:
        cpe = wfn.bind()
    except (TypeError, ValueError):
        return None
    if not validate_formatted_string(cpe).ok:
        return None
    record["product"] = {"value": value, "source": source, "evidence": evidence,
                         "confidence": 0.6 if any(e.get("verified") for e in evidence) else 0.3,
                         "note": decision.reason}
    return {"case": "B", "cpe": cpe, "vendor_variant_blocked": decision.vendor_variant}


def propose_case_c(record: dict[str, Any], decision: CaseDecision, index: Index, *,
                   provider: Provider, job: Job, now: "datetime | None" = None) -> "dict[str, Any] | None":
    """Contract 5.5: variant check already ran in ``case_for`` (a hit
    demotes to B before this is ever called). Two calls, vendor then
    product with the accepted vendor as a fixed component.

    F-44 (S-12/F11.3): same two fixes as case B, per component -- an
    agent-sourced value with no evidence is treated as "nothing usable"
    (never written, the record schema requires evidence for agent-*
    sources), and an already human-settled vendor/product is never asked
    for, let alone overwritten."""
    vendor_settled = str((record.get("vendor") or {}).get("source") or "").startswith("human:")
    if vendor_settled:
        vvalue = (record.get("vendor") or {}).get("value")
        if not vvalue:
            return None
    else:
        fixed = _fixed_components_block(record)
        vvalue, vevidence, vsource = _ask_component(record, "vendor", index, provider, job, "agent-gen-c",
                                                    fixed, ("vendor",), now=now)
        if vvalue is None or not vevidence:
            return None
        vvalue = normalize_raw(vvalue)
        record["vendor"] = {"value": vvalue, "source": vsource, "evidence": vevidence,
                            "confidence": 0.6 if any(e.get("verified") for e in vevidence) else 0.3,
                            "note": decision.reason}
    product_settled = str((record.get("product") or {}).get("source") or "").startswith("human:")
    if product_settled:
        pvalue = (record.get("product") or {}).get("value")
        if not pvalue:
            return None
    else:
        fixed = _fixed_components_block(record)
        pvalue, pevidence, psource = _ask_component(record, "product", index, provider, job, "agent-gen-c",
                                                    fixed, ("product",), now=now)
        if pvalue is None or not pevidence:
            return None
        pvalue = normalize_raw(pvalue)
        record["product"] = {"value": pvalue, "source": psource, "evidence": pevidence,
                             "confidence": 0.6 if any(e.get("verified") for e in pevidence) else 0.3,
                             "note": decision.reason}
    part = _wfn_component(record, "part")
    wfn = WFN(part=part if part in ("a", "o", "h") else "a", vendor=vvalue, product=pvalue,
              version=_wfn_component(record, "version"))
    try:
        cpe = wfn.bind()
    except (TypeError, ValueError):
        return None
    if not validate_formatted_string(cpe).ok:
        return None
    return {"case": "C", "cpe": cpe, "vendor_variant_blocked": None}


def propose(record: dict[str, Any], decision: CaseDecision, index: Index, *,
            provider: "Provider | None" = None, job: "Job | None" = None,
            now: "datetime | None" = None) -> "dict[str, Any] | None":
    """Contract 5: pure over ``record``/``index`` plus the given provider
    and job (never reaches for a store/tracker/jobs ledger -- 12.9)."""
    if decision.case is None:
        return None
    if decision.case == "A":
        return propose_case_a(record)
    if provider is None or job is None:
        raise GenerateError(f"case {decision.case}: needs a provider and a job")
    if decision.case == "B":
        return propose_case_b(record, decision, index, provider=provider, job=job, now=now)
    if decision.case == "C":
        return propose_case_c(record, decision, index, provider=provider, job=job, now=now)
    raise GenerateError(f"unknown case {decision.case!r}")


# ----------------------------------------------------------------- runner

def run(record: dict[str, Any], index: Index, tracker: Tracker, *, identity: str,
       provider: "Provider | None" = None, jobs: "JobStore | None" = None,
       now: "datetime | None" = None) -> dict[str, Any]:
    """The stateful wrapper (contract 5, 12.9). Runs on PENDING records
    only. A ``CaseDecision(None, ...)`` writes nothing and changes no
    state. A proposal that fails to bind/validate, or a model that
    returns nothing usable, moves the record to UNRESOLVED
    ``not_generatable:<case>``. Otherwise the record's ``proposal`` and
    ``rubric`` are written and the record moves to CANDIDATE when the
    gate passes, to UNVERIFIED when it is blocked specifically on
    evidence (rubric block G), or stays where it was."""
    from . import rubric as rubric_mod

    state = record.get("state")
    if state != "PENDING":
        raise GenerateError(f"{record['input_id']}: generate runs on PENDING records, not {state}")
    decision = case_for(record, index)
    if decision.case is None:
        return {"case": None, "reason": decision.reason, "state": state}

    job = None
    if decision.case != "A":
        if jobs is None or provider is None:
            raise GenerateError(f"case {decision.case}: needs a provider and a job store")
        component = "product" if decision.case == "B" else "vendor"
        job = jobs.create(record, GENERATE_STAGE, component,
                          trigger={"kind": "human", "identity": identity}, now=now)
        job.start(now=now)

    try:
        proposal = propose(record, decision, index, provider=provider, job=job, now=now)
    except GenerateError as exc:
        if job is not None:
            job.close("failed", error=str(exc)[:600], now=now)
        tracker.transition(record, "UNRESOLVED", actor="pipeline",
                           reason=f"not_generatable:{decision.case}", now=now)
        return {"case": decision.case, "reason": str(exc), "state": "UNRESOLVED"}

    if proposal is None:
        if job is not None:
            job.close("done", now=now)
        tracker.transition(record, "UNRESOLVED", actor="pipeline",
                           reason=f"not_generatable:{decision.case}", now=now)
        return {"case": decision.case, "reason": "no usable answer", "state": "UNRESOLVED"}

    if job is not None:
        job.close("done", now=now)
    record["proposal"] = proposal
    record["rubric"] = rubric_mod.score(record, decision, index)
    gates = record["rubric"]["gates"]
    if gates["candidate_ok"]:
        tracker.transition(record, "CANDIDATE", actor="pipeline", now=now)
        return {"case": decision.case, "reason": decision.reason, "state": "CANDIDATE"}
    if "G" in gates["blocking"]:
        tracker.transition(record, "UNVERIFIED", actor="pipeline", reason="evidence_unverified", now=now)
        return {"case": decision.case, "reason": decision.reason, "state": "UNVERIFIED"}
    tracker.store.save(record, now=now)
    return {"case": decision.case, "reason": decision.reason, "state": state}


__all__ = ["CASES", "DICT_SOURCES", "CaseDecision", "GenerateError", "FRAGMENT_RE",
           "case_for", "vendor_variant", "vendor_products_sample", "separator_profile",
           "title_attributes", "propose", "propose_case_a", "propose_case_b", "propose_case_c", "run"]
