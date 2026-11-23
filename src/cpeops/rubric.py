"""cpeops.rubric -- blocks A-G scoring and the candidate_ok gate (contract 6, ARCHITECTURE.md 8, 11.15).

Pure function of a record dict, a :class:`cpeops.generate.CaseDecision`
and an :class:`cpeops.resolve.Index` (contract 12.9): no store, no
tracker, no jobs ledger. ``score`` never sets a value on the record --
the caller (``cpeops.generate.run``) writes ``record["rubric"]``.

TODO(6b-ambiguity): block E's "the proposal introduces a token the
vendor never uses" clause and block G's "vendor's own domain" clause are
scored at the coarser level the contract's headline rule already
determines (separator match/mismatch; verified vs unverified evidence) --
a full token-vocabulary / domain-match check was not specified precisely
enough to implement without a design decision, and is left as a
refinement rather than guessed at.
"""

from __future__ import annotations

from typing import Any

from .generate import CaseDecision, DICT_SOURCES, separator_profile
from .resolve import version_kind

BLOCKS = ("A", "B", "C", "D", "E", "F", "G")
ACTIVE_COMPONENTS = ("part", "vendor", "product", "version")


def _block(score: int, evidence: str) -> dict[str, Any]:
    assert 1 <= score <= 5
    assert evidence
    return {"score": score, "evidence": evidence}


def _verified(comp: dict[str, Any] | None) -> bool:
    return any(e.get("verified") for e in ((comp or {}).get("evidence") or []))


# --------------------------------------------------------------------- A

def score_a(record: dict[str, Any]) -> dict[str, Any]:
    """Source (contract 6.1)."""
    sources: dict[str, str] = {}
    for name in ACTIVE_COMPONENTS:
        comp = record.get(name) or {}
        if comp.get("value") is not None:
            sources[name] = str(comp.get("source") or "")
    clean_prefixes = DICT_SOURCES + ("rule:", "regex:title")
    search_survivors = [n for n, s in sources.items() if s.startswith("search-heuristic")]
    agent = {n: s for n, s in sources.items() if s.startswith("agent-")}
    unevidenced = [n for n, s in agent.items() if not _verified(record.get(n))]
    if search_survivors or unevidenced:
        why = search_survivors + unevidenced
        return _block(1, f"unreplaced search-heuristic or unevidenced agent-* value: {', '.join(why)}")
    if agent:
        return _block(3, f"agent-* component(s) with verified evidence: {', '.join(sorted(agent))}")
    return _block(5, "every active component is dict:*/alias/rule:*/regex:title")


# --------------------------------------------------------------------- B

def score_b(record: dict[str, Any], decision: CaseDecision) -> dict[str, Any]:
    """Vendor (contract 6.2)."""
    comp = record.get("vendor") or {}
    src = str(comp.get("source") or "")
    if src in ("dict:pair", "dict:alias"):
        return _block(5, f"vendor source {src}")
    if decision.vendor_variant:
        return _block(3, f"case demoted by vendor_variant to existing {decision.vendor_variant!r} "
                         "(the human must see this was a containment rule, not a dictionary hit)")
    if src == "dict:dice":
        match = record.get("match") or {}
        if match.get("decision") == "auto":
            return _block(3, f"dice auto decision (score {match.get('dice')})")
        return _block(1, f"dice decision {match.get('decision')!r}, not auto")
    if src.startswith("agent-"):
        if _verified(comp):
            return _block(3, "L2/generated vendor with vendor-domain evidence")
        if decision.case == "C":
            return _block(1, "case C vendor without the variant check having produced a hit, and no verified evidence")
        return _block(1, "model vendor answer without evidence")
    return _block(1, f"vendor source {src!r} is neither dictionary nor a verified model answer")


# --------------------------------------------------------------------- C

def score_c(record: dict[str, Any]) -> dict[str, Any]:
    """Product (contract 6.3)."""
    comp = record.get("product") or {}
    src = str(comp.get("source") or "")
    if src in ("dict:pair", "dict:alias"):
        return _block(5, f"product source {src} (exact pair)")
    if src.startswith("agent-"):
        if _verified(comp):
            return _block(3, "model answer with vendor-page evidence naming the product")
        return _block(1, "model answer without verified evidence")
    if src == "dict:dice":
        match = record.get("match") or {}
        if match.get("decision") == "auto":
            return _block(3, "dictionary similarity match")
        return _block(1, "dictionary similarity match not in the auto band")
    if src.startswith("search-heuristic"):
        return _block(1, "search snippets only")
    return _block(1, f"product source {src!r} is not verified")


# --------------------------------------------------------------------- D

def score_d(record: dict[str, Any]) -> dict[str, Any]:
    """Version (contract 6.4). D=1 is a bug signal, not a normal outcome
    (I-3): a version whose source is not the input must not happen."""
    comp = record.get("version") or {}
    src = str(comp.get("source") or "")
    value = comp.get("value")
    if src == "rule:absent→any" and value == "*":
        return _block(5, "version absent in the input; explicit * with a note")
    if src != "regex:title":
        return _block(1, f"version source {src!r} is not the input (I-3 violation)")
    kind = version_kind(str(value)) if value else None
    if kind and kind != "bare":
        return _block(5, f"{kind} pattern cited from the input")
    return _block(3, "bare number cited from the input")


# --------------------------------------------------------------------- E

def score_e(record: dict[str, Any], decision: CaseDecision, index) -> dict[str, Any]:
    """Consistency (contract 6.5 -- the design bug 6a fixed: case C used
    to score E=1, which made ``all(score >= 2)`` refuse every case-C
    record forever; case C now scores 3)."""
    if decision.case == "C":
        return _block(3, "vendor new, no pattern to compare")
    vendor = (record.get("vendor") or {}).get("value") or ""
    product = (record.get("product") or {}).get("value") or ""
    if not vendor or not product:
        return _block(3, "vendor or product not yet known")
    dominant, share = separator_profile(vendor, index)
    if dominant not in ("_", "-", "."):
        return _block(3, f"vendor has no dominant separator (share {share})")
    used = [s for s in ("_", "-", ".") if s in product]
    if share < 0.80:
        return _block(3, f"dominance {share} < 0.80: no strong pattern to conform to")
    if not used:
        return _block(3, f"single-token proposal against a {dominant!r}-dominant vendor (dominance {share})")
    if dominant in used:
        return _block(5, f"vendor's dominant separator {dominant!r} (share {share}) used")
    return _block(1, f"proposal uses {sorted(used)} against a {dominant!r}-dominant vendor (dominance {share})")


# --------------------------------------------------------------------- F

def score_f(record: dict[str, Any]) -> dict[str, Any]:
    """Ambiguity (contract 6.6). Reads ``record.candidates`` and
    ``match.margin`` only; never writes them (11.11.1)."""
    candidates = record.get("candidates") or []
    match = record.get("match") or {}
    margin = match.get("margin")
    if len(candidates) <= 1:
        return _block(5, "single candidate (or none) above threshold")
    if margin is not None and margin > 0.10:
        return _block(5, f"margin {margin} > 0.10")
    if margin is not None and 0.05 <= margin <= 0.10:
        return _block(3, f"two-candidate margin {margin} (listed)")
    if margin is not None and margin < 0.05:
        return _block(1, f"{len(candidates)} candidates, margin {margin} < 0.05")
    return _block(3, f"{len(candidates)} candidates, margin unknown")


# --------------------------------------------------------------------- G

def score_g(record: dict[str, Any], decision: CaseDecision) -> dict[str, Any]:
    """Legitimacy (contract 6.7). Case A always scores 5 -- the pair is
    in the official dictionary by construction. On this machine
    (search.provider: session, F-11) B/C rarely reach verified evidence,
    which is why they settle at UNVERIFIED, not CANDIDATE (I-4; do not
    add a bypass)."""
    if decision.case == "A":
        return _block(5, "pair in the official dictionary (case A)")
    for name in ("vendor", "product"):
        comp = record.get(name) or {}
        if str(comp.get("source") or "").startswith("agent-") and _verified(comp):
            return _block(3, f"{name} verified on a vendor page")
    return _block(1, "not verified")


# ------------------------------------------------------------------ gates

def gates(blocks: dict[str, dict[str, Any]], case: "str | None") -> dict[str, Any]:
    """Contract 6, verbatim from section 8: ``candidate_ok = all(s >= 2)
    and G >= 3 and F >= 2 and D >= 3``; case C additionally needs
    ``B >= 3``. No average -- a candidate is blocked by its weakest
    block."""
    scores = {b: blocks[b]["score"] for b in BLOCKS}
    ok = all(scores[b] >= 2 for b in BLOCKS) and scores["G"] >= 3 and scores["F"] >= 2 and scores["D"] >= 3
    if case == "C":
        ok = ok and scores["B"] >= 3 and scores["G"] >= 3
    blocking: list[str] = []
    if not ok:
        for b in BLOCKS:
            if scores[b] < 2 and b not in blocking:
                blocking.append(b)
        if scores["G"] < 3 and "G" not in blocking:
            blocking.append("G")
        if scores["F"] < 2 and "F" not in blocking:
            blocking.append("F")
        if scores["D"] < 3 and "D" not in blocking:
            blocking.append("D")
        if case == "C":
            if scores["B"] < 3 and "B" not in blocking:
                blocking.append("B")
            if scores["G"] < 3 and "G" not in blocking:
                blocking.append("G")
    blocking = sorted(set(blocking), key=BLOCKS.index)
    return {"candidate_ok": bool(ok), "blocking": blocking}


def score(record: dict[str, Any], decision: CaseDecision, index) -> dict[str, Any]:
    """Contract 6: ``{A: {score, evidence}, ..., gates: {...}}``."""
    blocks = {
        "A": score_a(record),
        "B": score_b(record, decision),
        "C": score_c(record),
        "D": score_d(record),
        "E": score_e(record, decision, index),
        "F": score_f(record),
        "G": score_g(record, decision),
    }
    blocks["gates"] = gates(blocks, decision.case)
    return blocks


__all__ = ["BLOCKS", "gates", "score", "score_a", "score_b", "score_c", "score_d", "score_e",
           "score_f", "score_g"]
