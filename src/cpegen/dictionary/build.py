"""Building the official-layer snapshots (F10.8 split of ``dictionary.py``).

Everything here runs at build time against an external source — the NVD
CPE Products API or the local KGCS Neo4j — and writes the files the
runtime lookup (:mod:`.lookup`) only ever reads: the dictionary snapshot,
the version-range sidecar and the typeahead terms sidecar. Neo4j and the
NVD API are never a pipeline dependency; the seam between this module
and :mod:`.lookup` is exactly the official-source edge.
"""

from __future__ import annotations

import gzip
import json
import os
import time
from pathlib import Path
from typing import Callable

from ..nvd import API_URL
from ..validator import validate_formatted_string
from ..wfn import split_formatted_string
from .lookup import LocalDictionary
from .paths import DEFAULT_RANGES, DEFAULT_SNAPSHOT, DEFAULT_TERMS

PAGE_SIZE = 10_000          # API maximum for the CPE Products endpoint

FetchPage = Callable[[int, int], dict]

def _api_fetch(api_key: str | None) -> FetchPage:
    """Default page fetcher: throttled, with backoff on 429/5xx."""
    import requests

    min_interval = 0.7 if api_key else 6.5
    last = 0.0

    def fetch(start_index: int, page_size: int) -> dict:
        nonlocal last
        headers = {"apiKey": api_key} if api_key else {}
        for attempt in range(5):
            wait = last + min_interval - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            last = time.monotonic()
            resp = requests.get(
                API_URL,
                params={"startIndex": start_index,
                        "resultsPerPage": page_size},
                headers=headers, timeout=120)
            if resp.status_code in (403, 429) or resp.status_code >= 500:
                time.sleep(min(30 * (attempt + 1), 120))
                continue
            resp.raise_for_status()
            return resp.json()
        resp.raise_for_status()
        return {}  # unreachable; keeps the type checker honest

    return fetch


def _neo4j_fetch(url: str | None = None, user: str | None = None,
                 password: str | None = None, database: str | None = None,
                 post: Callable[..., dict] | None = None) -> FetchPage:
    """Page fetcher over a local KGCS Neo4j (Platform nodes = CPE dict).

    Speaks the plain Neo4j HTTP transactional API through ``requests`` —
    no driver dependency. Returns pages in the same shape as the NVD
    API, so :func:`build_snapshot` (and its resume logic) is source-
    agnostic. ``post`` is injectable for offline tests.

    Config via env when not passed: ``NEO4J_URL`` (default
    ``http://localhost:7474``), ``NEO4J_USER`` (default ``neo4j``),
    ``NEO4J_PASSWORD``, ``NEO4J_DATABASE`` (default ``neo4j``).
    """
    url = (url or os.environ.get("NEO4J_URL", "http://localhost:7474")).rstrip("/")
    user = user or os.environ.get("NEO4J_USER", "neo4j")
    password = password or os.environ.get("NEO4J_PASSWORD", "")
    database = database or os.environ.get("NEO4J_DATABASE", "neo4j")
    endpoint = f"{url}/db/{database}/tx/commit"

    if post is None:
        import requests

        def post(statement: str, parameters: dict) -> dict:
            resp = requests.post(
                endpoint,
                json={"statements": [{"statement": statement,
                                      "parameters": parameters}]},
                auth=(user, password), timeout=300)
            resp.raise_for_status()
            data = resp.json()
            if data.get("errors"):
                raise RuntimeError(f"neo4j: {data['errors']}")
            return data

    total: int | None = None

    def fetch(start_index: int, page_size: int) -> dict:
        nonlocal total
        if total is None:
            data = post("MATCH (p:Platform) RETURN count(*)", {})
            total = data["results"][0]["data"][0]["row"][0]
        data = post(
            "MATCH (p:Platform) "
            "RETURN p.cpeUri, p.cpeNameId, p.deprecated, "
            "p.vendor, p.product, p.version "
            "ORDER BY p.cpeNameId SKIP $skip LIMIT $limit",
            {"skip": start_index, "limit": page_size})
        rows = [d["row"] for d in data["results"][0]["data"]]
        products = []
        for uri, name_id, deprecated, vendor, product, version in rows:
            title = " ".join(v for v in (vendor, product, version)
                             if v and v != "*")
            products.append({"cpe": {
                "cpeName": uri or "", "cpeNameId": name_id or "",
                "titles": [{"title": title, "lang": "en"}] if title else [],
                "deprecated": bool(deprecated)}})
        return {"totalResults": total, "resultsPerPage": len(rows),
                "products": products}

    return fetch


def _neo4j_ranges_fetch(url: str | None = None, user: str | None = None,
                        password: str | None = None,
                        database: str | None = None,
                        post: Callable[..., dict] | None = None,
                        include_inactive: bool = False) -> FetchPage:
    """Page fetcher over the KGCS ``PlatformConfiguration`` nodes.

    These are the NVD's *vulnerable configurations*: the intensional side
    of the dictionary. Where ``Platform`` enumerates concrete CPEs, this
    label states version **ranges** for a ``vendor:product`` pair, which
    is how the NVD models most of the version space (206.277 of 645.027
    nodes carry at least one bound; 64.660 distinct pairs).

    Only ``configStatus = 'Active'`` by default: the inactive ones are
    superseded criteria and would resurrect ranges the NVD has retired.
    No relationship traversal is needed — ``criteria`` is a full CPE 2.3
    string and carries part/vendor/product itself.
    """
    url = (url or os.environ.get("NEO4J_URL", "http://localhost:7474")).rstrip("/")
    user = user or os.environ.get("NEO4J_USER", "neo4j")
    password = password or os.environ.get("NEO4J_PASSWORD", "")
    database = database or os.environ.get("NEO4J_DATABASE", "neo4j")
    endpoint = f"{url}/db/{database}/tx/commit"

    if post is None:
        import requests

        def post(statement: str, parameters: dict) -> dict:
            resp = requests.post(
                endpoint,
                json={"statements": [{"statement": statement,
                                      "parameters": parameters}]},
                auth=(user, password), timeout=300)
            resp.raise_for_status()
            data = resp.json()
            if data.get("errors"):
                raise RuntimeError(f"neo4j: {data['errors']}")
            return data

    where = (
        "WHERE (coalesce(p.versionStartIncluding,'') <> '' "
        "OR coalesce(p.versionStartExcluding,'') <> '' "
        "OR coalesce(p.versionEndIncluding,'') <> '' "
        "OR coalesce(p.versionEndExcluding,'') <> '') "
    )
    if not include_inactive:
        where += "AND p.configStatus = 'Active' "
    total: int | None = None

    def fetch(start_index: int, page_size: int) -> dict:
        nonlocal total
        if total is None:
            data = post(f"MATCH (p:PlatformConfiguration) {where}"
                        "RETURN count(*)", {})
            total = data["results"][0]["data"][0]["row"][0]
        data = post(
            f"MATCH (p:PlatformConfiguration) {where}"
            "RETURN p.criteria, p.versionStartIncluding, "
            "p.versionStartExcluding, p.versionEndIncluding, "
            "p.versionEndExcluding "
            "ORDER BY p.matchCriteriaId SKIP $skip LIMIT $limit",
            {"skip": start_index, "limit": page_size})
        rows = [d["row"] for d in data["results"][0]["data"]]
        return {"totalResults": total, "resultsPerPage": len(rows),
                "rows": rows}

    return fetch


def _neo4j_target(url: str | None = None, database: str | None = None,
                  **_ignored) -> str:
    """Human-readable description of the Neo4j endpoint we will query."""
    url = (url or os.environ.get("NEO4J_URL", "http://localhost:7474")).rstrip("/")
    database = database or os.environ.get("NEO4J_DATABASE", "neo4j")
    return f"{url}/db/{database}"


def build_ranges(out_path: Path = DEFAULT_RANGES,
                 fetch: FetchPage | None = None,
                 page_size: int = PAGE_SIZE,
                 progress: Callable[[int, int], None] | None = None,
                 **fetch_kwargs) -> dict:
    """Dump the per-pair version ranges to ``out_path`` (JSONL, gzipped).

    One row per ``(vendor, product)`` with its distinct range tuples, in
    the dictionary's own escaped component form so it keys straight into
    ``LocalDictionary.by_pair``. Built at the PC against the local KGCS;
    the runtime only ever reads the file (Neo4j is never a pipeline
    dependency).
    """
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if fetch is None:
        fetch = _neo4j_ranges_fetch(**fetch_kwargs)

    pairs: dict[tuple[str, str], set[tuple[str, str, str, str]]] = {}
    stats = {"rows": 0, "malformed": 0, "pairs": 0, "ranges": 0,
             "target": _neo4j_target(**fetch_kwargs)}
    index, total = 0, None
    while total is None or index < total:
        page = fetch(index, page_size)
        total = page.get("totalResults", 0)
        rows = page.get("rows", [])
        for criteria, si, se, ei, ee in rows:
            comps = split_formatted_string(criteria or "")
            if len(comps) != 13:
                stats["malformed"] += 1
                continue
            bounds = (si or "", se or "", ei or "", ee or "")
            if not any(bounds):
                continue
            pairs.setdefault((comps[3], comps[4]), set()).add(bounds)
            stats["rows"] += 1
        got = page.get("resultsPerPage", len(rows)) or len(rows)
        index += got
        if progress:
            progress(index, total)
        if not rows:
            break

    if not pairs:
        # A build that finds nothing is a misconfiguration, not an empty
        # dictionary: 206k of the KGCS's 645k PlatformConfiguration nodes
        # carry a bound. Writing an empty sidecar would be worse than
        # failing — it loads silently and every version reads "unknown"
        # forever (observed 2026-08-13: the KGCS database is named
        # "kgcs-dv3", the client defaulted to "neo4j" and reported
        # success over zero rows).
        raise RuntimeError(
            f"no version ranges found at {stats['target']} — check "
            f"NEO4J_DATABASE (the KGCS graph is not in the default "
            f"'neo4j' database), NEO4J_URL and the credentials. "
            f"Nothing was written to {out_path}.")

    with gzip.open(out_path, "wt", encoding="utf-8") as out:
        for (vendor, product), bounds in sorted(pairs.items()):
            out.write(json.dumps(
                {"v": vendor, "p": product, "r": sorted(bounds)},
                ensure_ascii=False) + "\n")
            stats["ranges"] += len(bounds)
    stats["pairs"] = len(pairs)
    return stats


def _entry_from_product(p: dict) -> dict:
    titles = p.get("titles", [])
    title = next((t["title"] for t in titles if t.get("lang") == "en"),
                 titles[0]["title"] if titles else "")
    return {"cpeName": p.get("cpeName", ""),
            "cpeNameId": p.get("cpeNameId", ""),
            "title": title,
            "deprecated": bool(p.get("deprecated", False))}


def build_snapshot(out_path: Path = DEFAULT_SNAPSHOT,
                   api_key: str | None = None,
                   fetch: FetchPage | None = None,
                   source: str = "nvd",
                   page_size: int = PAGE_SIZE,
                   progress: Callable[[int, int], None] | None = None,
                   ) -> dict:
    """Dump the full CPE dictionary to ``out_path`` (JSONL, gzipped).

    Resumable: progress is checkpointed to ``<out>.meta.json`` after
    every page and rows are appended to ``<out>.part``; rerunning after
    an interruption continues from the last complete page. On completion
    the part file is compressed into ``out_path`` and removed.

    Returns the final meta dict (total, fetched, invalid, built pages).
    """
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    part_path = out_path.with_suffix(out_path.suffix + ".part")
    meta_path = out_path.with_suffix(out_path.suffix + ".meta.json")
    if fetch is None:
        fetch = (_neo4j_fetch() if source == "neo4j"
                 else _api_fetch(api_key or os.environ.get("NVD_API_KEY")))

    meta = {"done": False, "resume_index": 0, "total": None,
            "fetched": 0, "invalid": 0, "page_size": page_size,
            "source": source}
    if meta_path.exists() and part_path.exists():
        saved = json.loads(meta_path.read_text(encoding="utf-8"))
        if not saved.get("done") and saved.get("page_size") == page_size:
            meta = saved

    mode = "a" if meta["resume_index"] else "w"
    with open(part_path, mode, encoding="utf-8") as out:
        while meta["total"] is None or meta["resume_index"] < meta["total"]:
            data = fetch(meta["resume_index"], page_size)
            meta["total"] = data.get("totalResults", 0)
            products = data.get("products", [])
            for p in products:
                entry = _entry_from_product(p["cpe"] if "cpe" in p else p)
                if not validate_formatted_string(entry["cpeName"]).ok:
                    meta["invalid"] += 1  # kept, but counted: NVD is the
                    # reference — a grammar drift there must be visible
                out.write(json.dumps(entry, ensure_ascii=False) + "\n")
                meta["fetched"] += 1
            got = data.get("resultsPerPage", len(products)) or len(products)
            meta["resume_index"] += got
            meta_path.write_text(json.dumps(meta), encoding="utf-8")
            if progress:
                progress(meta["resume_index"], meta["total"])
            if not products:  # server returned an empty page: stop
                break

    with open(part_path, "rb") as src, gzip.open(out_path, "wb") as dst:
        while chunk := src.read(1 << 20):
            dst.write(chunk)
    meta["done"] = True
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    part_path.unlink()
    return meta


def build_terms_sidecar(dictionary_path: Path | str = DEFAULT_SNAPSHOT,
                        out_path: Path | str = DEFAULT_TERMS) -> dict:
    """Compact vendor/product term list for the ``cpegen review`` typeahead.

    Governance, not just UX (decision 2026-08-14, typeahead design note):
    every vendor/product picked from the dictionary instead of hand-typed
    avoids an invented spelling -> fewer accidental NIEs, cleaner gold.

    Derived from the snapshot's ``by_pair`` index (never a smaller
    reimplementation): vendors with their total CPE count (24.5k in the
    2026-07-02 snapshot), and vendor -> [(product, count)] pairs (151k).
    Deliberately NOT the ``PairIndex``/alias machinery — the typeahead only
    needs literal prefix/substring/clean() matching, not Dice search, and
    building it this way skips ~48s of index construction the review server
    would otherwise pay at every startup.

    Written gzip-compressed JSON (a few MB from the 1.77M-row snapshot,
    loads in milliseconds) so the review server never has to hold the full
    snapshot (~900MB) in memory just to power a typeahead.
    """
    d = LocalDictionary.load(dictionary_path, build_index=False)
    vendor_counts: dict[str, int] = {}
    pairs: dict[str, dict[str, int]] = {}
    for (vendor, product), entries in d.by_pair.items():
        n = len(entries)
        vendor_counts[vendor] = vendor_counts.get(vendor, 0) + n
        bucket = pairs.setdefault(vendor, {})
        bucket[product] = bucket.get(product, 0) + n
    vendors_sorted = sorted(vendor_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    pairs_sorted = {
        vendor: sorted(products.items(), key=lambda kv: (-kv[1], kv[0]))
        for vendor, products in pairs.items()
    }
    payload = {"vendors": vendors_sorted, "pairs": pairs_sorted}
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(out_path, "wt", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False)
    return {"vendors": len(vendors_sorted),
            "pairs": sum(len(v) for v in pairs_sorted.values())}
