"""Historical cpegen subcommands, registered on the single cpeops parser.

Usage (through the unified CLI, D-8 — `cpegen` is an alias of `cpeops`):
    cpegen validate "cpe:2.3:a:vendor:product:1.0:*:*:*:*:*:*:*"
    cpegen review --queue data/gold/queues/<queue>.csv --identity <who>
    cpegen reclassify --input out/run1/results.csv --output out/re1
    cpegen inventory --output inventory.csv             # local software
    cpegen vulns --input out/run1/results.csv           # CVE applicability

The old `cpegen run` / `cpegen agent` product path was retired in F10.8
step 5: the record pipeline (`cpeops batch` + `cpeops export --results`)
replaces it (D-4 condition 2). `bench` and `escalate` keep the extraction
engine (`pipeline.run`) for the F7 measurement tooling.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .validator import validate_formatted_string


def cmd_validate(args: argparse.Namespace) -> int:
    exit_code = 0
    for cpe in args.cpe:
        result = validate_formatted_string(cpe)
        if result.ok:
            print(f"VALID    {cpe}")
        else:
            exit_code = 1
            print(f"INVALID  {cpe}")
            for err in result.errors:
                print(f"         - {err}")
    return exit_code


def cmd_inventory(args: argparse.Namespace) -> int:
    from .inventory import collect, write_csv

    items = collect(keep_noise=args.keep_noise)
    out = Path(args.output)
    write_csv(items, out)
    print(f"Inventory: {len(items)} items -> {out}")
    print(f"Next: cpeops batch --input {out} --origin <name> --stage l0 "
          f"--identity <who>")
    return 0


def cmd_curate(args: argparse.Namespace) -> int:
    from .curate import curate_file

    def progress(done: int) -> None:
        print(f"\r[{done}] rows curated", end="", file=sys.stderr, flush=True)

    stats = curate_file(Path(args.input), Path(args.output),
                        limit=args.limit, progress=progress)
    print(file=sys.stderr)
    s = stats.as_dict()
    print(f"Curated {s['rows_kept']}/{s['rows_read']} rows -> "
          f"{Path(args.output) / 'catalog_parsed.csv'}")
    print(f"Aliases: {s['aliases_valid']} valid "
          f"({s['aliases_normalized']} salvaged by WFN normalization), "
          f"{s['aliases_dropped']} dropped (ABNF), "
          f"{s['aliases_deduped']} deduped")
    print(f"Rejected rows: {s['rows_rejected_no_cpe']} no CPE, "
          f"{s['rows_rejected_all_aliases_invalid']} all aliases invalid, "
          f"{s['keys_duplicated']} duplicate keys, "
          f"{s['rows_malformed']} malformed "
          f"-> {Path(args.output) / 'rejects.log'}")
    return 0


def cmd_dict(args: argparse.Namespace) -> int:
    from .dictionary import (
        DEFAULT_RANGES,
        DEFAULT_SNAPSHOT,
        LocalDictionary,
        build_ranges,
        build_snapshot,
    )

    path = Path(args.snapshot or DEFAULT_SNAPSHOT)
    ranges_path = Path(args.ranges or DEFAULT_RANGES)
    if args.build_ranges:
        def progress(done: int, total: int) -> None:
            print(f"\r[{done}/{total}] platform configurations", end="",
                  file=sys.stderr, flush=True)

        from .dictionary import _neo4j_target

        target = _neo4j_target(url=args.neo4j_url,
                               database=args.neo4j_database)
        print(f"Source: {target}", file=sys.stderr)
        try:
            stats = build_ranges(ranges_path, progress=progress,
                                 include_inactive=args.include_inactive,
                                 url=args.neo4j_url,
                                 database=args.neo4j_database)
        except RuntimeError as exc:
            print(file=sys.stderr)
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        print(file=sys.stderr)
        print(f"Ranges: {stats['ranges']} distinct ranges over "
              f"{stats['pairs']} vendor:product pairs "
              f"({stats['rows']} configurations, {stats['malformed']} "
              f"malformed) -> {ranges_path}")
        return 0
    if args.build:
        def progress(done: int, total: int) -> None:
            print(f"\r[{done}/{total}] dictionary entries", end="",
                  file=sys.stderr, flush=True)

        source = "neo4j" if args.from_neo4j else "nvd"
        meta = build_snapshot(path, source=source, progress=progress)
        print(file=sys.stderr)
        print(f"Snapshot ({source}): {meta['fetched']} entries "
              f"({meta['invalid']} failed ABNF, kept+counted) -> {path}")
        return 0
    if args.export_terms:
        from .dictionary import DEFAULT_TERMS, build_terms_sidecar

        terms_path = Path(args.terms or DEFAULT_TERMS)
        if not path.exists():
            print(f"No snapshot at {path}. Build one first with: "
                  f"cpegen dict --build")
            return 1
        stats = build_terms_sidecar(path, terms_path)
        print(f"Terms sidecar: {stats['vendors']} vendors, "
              f"{stats['pairs']} vendor:product pairs -> {terms_path}")
        return 0
    if not path.exists():
        print(f"No snapshot at {path}. Build one with: "
              f"cpegen dict --build   (needs network; NVD_API_KEY "
              f"recommended: ~3 min vs ~30 min)")
        return 1
    d = LocalDictionary.load(path, ranges_path=ranges_path)
    if d.ranges:
        print(f"Ranges {ranges_path}: "
              f"{sum(len(v) for v in d.ranges.values())} ranges over "
              f"{len(d.ranges)} pairs")
    print(f"Snapshot {path}: {d.size} entries, "
          f"{len(d.by_pair)} vendor:product pairs, "
          f"{len(d.vendor_reps)} vendors, {len(d.product_reps)} products")
    print(f"Bigram index: {len(d.index)} pairs, "
          f"{len(d.index.postings)} distinct bigrams")
    multi = sum(1 for v in d.aliases.variants.values() if len(v) > 1)
    print(f"Vendor aliases: {len(d.aliases.variants)} clean keys "
          f"({multi} with coexisting variants), "
          f"{len(d.aliases.seed)} seed renames validated"
          + (f", dropped {d.aliases.dropped_seed}"
             if d.aliases.dropped_seed else ""))
    if args.aliases_out:
        from .dictionary import write_alias_table

        n = write_alias_table(d, Path(args.aliases_out))
        print(f"Alias table: {n} rows -> {args.aliases_out}")
    return 0


def cmd_tier(args: argparse.Namespace) -> int:
    from .tiering import tier_file

    def progress(done: int) -> None:
        print(f"\r[{done}] rows tiered", end="", file=sys.stderr, flush=True)

    stats = tier_file(Path(args.input), Path(args.output),
                      dictionary_path=Path(args.dict) if args.dict else None,
                      progress=progress)
    print(file=sys.stderr)
    print(f"Tier A: {stats['tier_a']}  Tier B: {stats['tier_b']} "
          f"(of which human-created: {stats['tier_b_human_created']})  "
          f"Quarantine: {stats['quarantine']}")
    if stats["dictionary"]:
        print(f"Contrast vs {stats['dictionary_size']} dictionary entries: "
              f"{stats['aliases_in_dict']}/{stats['aliases_contrasted']} "
              f"aliases exact in dict ({stats['aliases_deprecated']} "
              f"deprecated), {stats['aliases_pair_known']} pairs known")
    print(f"-> {Path(args.output)}/catalog_tier_[ab].csv, quarantine.csv, "
          f"tier_metrics.json")
    return 0


def cmd_split(args: argparse.Namespace) -> int:
    from .splits import DEFAULT_FRACTIONS, split_catalog

    fractions = None
    if args.fractions:
        parts = [float(x) for x in args.fractions.split(",")]
        if len(parts) != 3:
            print("--fractions needs three comma-separated values "
                  "(benchmark_gold,test,train)")
            return 1
        fractions = dict(zip(("benchmark_gold", "test", "train"), parts))
    stats = split_catalog(Path(args.tier_a), Path(args.tier_b),
                          Path(args.output), seed=args.seed,
                          fractions=fractions)
    c = stats["counts"]
    print(f"Splits (seed {stats['seed']}, {stats['families']} product "
          f"families over {stats['rows']} rows):")
    for name, n in c.items():
        print(f"  {name}: {n}")
    print(f"-> {Path(args.output) / 'splits'}/, MANIFEST.md")
    return 0


def cmd_bench(args: argparse.Namespace) -> int:
    import json as _json
    import os

    from .benchmark import run_benchmark

    if args.no_reasoning:
        extra = _json.loads(os.environ.get("CPEGEN_OPENAI_EXTRA") or "{}")
        extra.setdefault("reasoning", "off")
        os.environ["CPEGEN_OPENAI_EXTRA"] = _json.dumps(extra)
    models = [m.strip() for m in args.models.split(",") if m.strip()]
    modes = [m.strip() for m in args.modes.split(",") if m.strip()]
    summaries = run_benchmark(
        input_path=Path(args.input), output_dir=Path(args.output),
        models=models, modes=modes, provider_name=args.provider,
        dictionary_path=Path(args.dict) if args.dict else None,
        offline=args.offline, limit=args.limit,
        cache_path=Path(args.cache) if args.cache else None,
        log=lambda msg: print(msg, file=sys.stderr))
    print(f"{len(summaries)} combos -> "
          f"{Path(args.output) / 'bench_report.md'}")
    for s in summaries:
        print(f"  {s['model']} [{s['mode']}]: "
              f"product F1 strict {s.get('product_f1_strict', 0):.3f}, "
              f"p50 {s['latency_ms_p50']} ms")
    return 0


def cmd_titles(args: argparse.Namespace) -> int:
    from .titles import extract_titles

    def progress(done: int) -> None:
        print(f"\r[{done}] rows scanned", end="", file=sys.stderr, flush=True)

    stats = extract_titles(
        Path(args.input), Path(args.output),
        cols=[c.strip() for c in args.cols.split(",") if c.strip()],
        version_col=args.version_col, sep=args.sep,
        keep_noise=args.keep_noise, progress=progress)
    print(file=sys.stderr)
    print(f"Titles: {stats['written']} written from {stats['rows_read']} "
          f"rows ({stats['duplicates']} duplicates, {stats['noise']} noise, "
          f"{stats['garbage']} garbage, {stats['too_short']} too short) "
          f"-> {args.output}")
    return 0


def cmd_sample(args: argparse.Namespace) -> int:
    import json as _json

    from .dictionary import LocalDictionary
    from .sampling import (
        build_queue_rows,
        read_titles,
        sample_stratified,
        write_queue_csv,
    )

    titles = read_titles(Path(args.input))
    sample = sample_stratified(titles, seed=args.seed,
                               n_random=args.n_random, n_hard=args.n_hard)
    dictionary = (LocalDictionary.load(Path(args.dict)) if args.dict else None)
    rows = build_queue_rows(sample, args.origin, dictionary=dictionary)
    out_path = Path(args.output)
    write_queue_csv(rows, out_path)

    provenance = {
        "origin": args.origin, "source": str(args.input),
        "seed": args.seed, "n_random_requested": args.n_random,
        "n_hard_requested": args.n_hard,
        "n_random_drawn": len(sample.random_titles),
        "n_hard_drawn": len(sample.hard_titles),
        "population": sample.population,
        "hard_population": sample.hard_population,
        "dictionary": str(args.dict) if args.dict else None,
        "queue": str(out_path),
    }
    prov_path = out_path.with_suffix(out_path.suffix + ".provenance.json")
    prov_path.write_text(_json.dumps(provenance, indent=2) + "\n",
                         encoding="utf-8")
    print(f"Sample {args.origin}: {len(sample.random_titles)} random + "
          f"{len(sample.hard_titles)} hard "
          f"(population {sample.population}, {sample.hard_population} hard) "
          f"-> {out_path}")
    print(f"Provenance -> {prov_path}")
    return 0


def cmd_review(args: argparse.Namespace) -> int:
    from .review_web import VerdictError, serve

    try:
        serve(queue_path=Path(args.queue), identity=args.identity,
              port=args.port,
              output_path=Path(args.output) if args.output else None,
              terms_path=Path(args.terms) if args.terms else None,
              dictionary_path=Path(args.dict) if args.dict else None,
              motherhacker_dict=Path(args.motherhacker_dict)
              if args.motherhacker_dict else None,
              custom_dict_dir=Path(args.custom_dict_dir)
              if args.custom_dict_dir else None,
              assist_provider=args.assist_provider,
              assist_model=args.assist_model)
    except VerdictError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


def cmd_escalate(args: argparse.Namespace) -> int:
    from .cascade import escalate_results

    def progress(done: int, total: int) -> None:
        print(f"\r[{done}/{total}] escalated", end="", file=sys.stderr,
              flush=True)

    stats = escalate_results(
        fast_results=Path(args.input), output_dir=Path(args.output),
        model=args.model, provider_name=args.provider,
        offline=args.offline,
        cache_path=Path(args.cache) if args.cache else None,
        dictionary_path=Path(args.dict) if args.dict else None,
        limit=args.limit, progress=progress)
    print(file=sys.stderr)
    print(f"Cascade: {stats['tail']}/{stats['rows']} rows in the tail, "
          f"{stats['escalated_done']} escalated; M1x "
          f"{stats['m1x_before']} -> {stats['m1x_after']}")
    for t, n in list(stats["transitions"].items())[:8]:
        print(f"  {n:6d}  {t}")
    print(f"-> {Path(args.output) / 'results_merged.csv'}")
    return 0


def cmd_reclassify(args: argparse.Namespace) -> int:
    from .dictionary import HybridDictionary, LocalDictionary, layered_dictionary
    from .nvd import NVDClient
    from .pipeline import reclassify_results

    def progress(done: int, total: int) -> None:
        print(f"\r[{done}/{total}] reclassified", end="", file=sys.stderr,
              flush=True)

    nvd = NVDClient(Path(args.cache) if args.cache
                    else Path("data/cache/nvd_cache.json"),
                    offline=args.offline)
    lookup = (HybridDictionary(
                  LocalDictionary.load(Path(args.dict),
                                       ranges_path=Path(args.ranges)
                                       if args.ranges else None), nvd)
              if args.dict else nvd)
    # WP2: layer MotherHacker/origin custom dictionaries on top, even when
    # neither is given (transparent pass-through — no-regression contract).
    lookup = layered_dictionary(
        lookup,
        Path(args.motherhacker_dict) if args.motherhacker_dict else None,
        Path(args.custom_dict) if args.custom_dict else None,
        args.origin or "")
    stats = reclassify_results(Path(args.input), Path(args.output), lookup,
                               progress=progress)
    print(file=sys.stderr)
    print(f"Reclassified {stats['reclassified']}/{stats['rows']} rows "
          f"({stats['unchanged_invalid']} without valid CPE, "
          f"{stats['cpe_mismatch']} rebuild mismatches)")
    print(f"Canonicalized CPEs: {stats.get('canonicalized', 0)}  "
          f"flagged for review: {stats.get('needs_review', 0)}")
    if stats.get("lookup_sources"):
        print("  lookup: " + "  ".join(
            f"{k}={v}" for k, v in sorted(stats["lookup_sources"].items(),
                                          key=lambda x: -x[1])))
    if stats.get("dictionary_sources"):
        print("  dictionary: " + "  ".join(
            f"{k}={v}" for k, v in sorted(
                stats["dictionary_sources"].items(), key=lambda x: -x[1])))
    if stats.get("decisions"):
        print("  bands: " + "  ".join(
            f"{k}={v}" for k, v in sorted(stats["decisions"].items(),
                                          key=lambda x: -x[1])))
    for t, n in sorted(stats["transitions"].items(), key=lambda x: -x[1])[:12]:
        print(f"  {n:6d}  {t}")
    print(f"-> {Path(args.output) / 'results.csv'}")
    return 0


def cmd_vulns(args: argparse.Namespace) -> int:
    from .vulns import CVEClient, check_results, write_csv

    def progress(done: int, total: int) -> None:
        print(f"\r[{done}/{total}] checked", end="", file=sys.stderr, flush=True)

    client = CVEClient(cache_path=Path(args.cache) if args.cache else
                       Path("data/cache/cve_cache.json"),
                       offline=args.offline)
    rules = tuple(r.strip().upper() for r in args.rules.split(","))
    vrows = check_results(Path(args.input), client, rules=rules,
                          progress=progress)
    print(file=sys.stderr)
    out = Path(args.output)
    write_csv(vrows, out)
    n_vuln = sum(1 for v in vrows if v.vulnerable)
    n_err = sum(1 for v in vrows if v.error)
    print(f"Checked {len(vrows)} CPEs (rules {','.join(rules)}): "
          f"{n_vuln} vulnerable, {n_err} errors -> {out}")
    return 0


def register_subcommands(sub) -> None:
    """Register every cpegen subcommand on an argparse subparsers object.

    Called by ``cpeops.cli.build_parser`` (D-8, 2026-09-01): a single
    parser serves both console scripts — ``cpeops`` is the namespace and
    ``cpegen`` stays as an alias of the same main.
    """

    p_val = sub.add_parser("validate", help="validate CPE 2.3 formatted strings")
    p_val.add_argument("cpe", nargs="+", help="formatted string(s) to validate")
    p_val.set_defaults(func=cmd_validate)

    p_inv = sub.add_parser(
        "inventory",
        help="collect the local software inventory (Windows registry / dpkg / rpm)")
    p_inv.add_argument("--output", default="data/inventory/inventory.csv",
                       help="output CSV (title,name,version,vendor,source)")
    p_inv.add_argument("--keep-noise", action="store_true", dest="keep_noise",
                       help="keep KB updates, hotfixes and other inventory noise")
    p_inv.set_defaults(func=cmd_inventory)

    p_cur = sub.add_parser(
        "curate",
        help="parse + ABNF-validate an SCCM products.csv export "
             "(steps 1-2 of docs/historical/2026-08-04-data-curation-plan.md)")
    p_cur.add_argument("--input", required=True,
                       help="products.csv export (UTF-8, ';'-separated)")
    p_cur.add_argument("--output", default="data/curated",
                       help="output directory (catalog_parsed.csv, "
                            "rejects.log, curation_metrics.json)")
    p_cur.add_argument("--limit", type=int, default=None,
                       help="keep only the first N curated rows")
    p_cur.set_defaults(func=cmd_curate)

    p_dic = sub.add_parser(
        "dict",
        help="build or inspect the local CPE dictionary snapshot "
             "(full NVD dump; first-pass lookups then skip the API)")
    p_dic.add_argument("--build", action="store_true",
                       help="download the full CPE dictionary (resumable)")
    p_dic.add_argument("--from-neo4j", action="store_true", dest="from_neo4j",
                       help="build from the local KGCS Neo4j (Platform "
                            "nodes) via the HTTP API instead of the NVD "
                            "API; env: NEO4J_URL/NEO4J_USER/NEO4J_PASSWORD"
                            "/NEO4J_DATABASE")
    p_dic.add_argument("--snapshot", default=None,
                       help="snapshot path (default "
                            "data/cache/cpe_dictionary.jsonl.gz)")
    p_dic.add_argument("--build-ranges", action="store_true",
                       dest="build_ranges",
                       help="build the version-range sidecar from the local "
                            "KGCS (PlatformConfiguration nodes); needs "
                            "NEO4J_* env, and is the only source of ranges "
                            "(the CPE Products API does not carry them)")
    p_dic.add_argument("--include-inactive", action="store_true",
                       dest="include_inactive",
                       help="also take configStatus=Inactive ranges "
                            "(superseded criteria; off by default)")
    p_dic.add_argument("--ranges", default=None,
                       help="ranges sidecar path (default "
                            "data/cache/cpe_ranges.jsonl.gz)")
    p_dic.add_argument("--neo4j-database", default=None,
                       dest="neo4j_database",
                       help="Neo4j database holding the KGCS graph "
                            "(default: NEO4J_DATABASE, then 'neo4j'). The "
                            "KGCS is NOT in the default database")
    p_dic.add_argument("--neo4j-url", default=None, dest="neo4j_url",
                       help="Neo4j HTTP endpoint (default: NEO4J_URL, "
                            "then http://localhost:7474)")
    p_dic.add_argument("--aliases-out", default=None, dest="aliases_out",
                       help="materialize the vendor alias table to CSV "
                            "(coexisting canonical variants + validated "
                            "seed renames)")
    p_dic.add_argument("--export-terms", action="store_true", dest="export_terms",
                       help="build the compact vendor/product typeahead "
                            "sidecar for 'cpegen review' (data/cache/"
                            "cpe_terms.json.gz) from the snapshot")
    p_dic.add_argument("--terms", default=None,
                       help="typeahead sidecar path (default: "
                            "data/cache/cpe_terms.json.gz)")
    p_dic.set_defaults(func=cmd_dict)

    p_tier = sub.add_parser(
        "tier",
        help="tier the curated catalog (A/B/quarantine) and contrast it "
             "against the local dictionary (steps 3-4 of the curation plan)")
    p_tier.add_argument("--input", default="data/curated/catalog_parsed.csv",
                        help="catalog_parsed.csv from 'cpegen curate'")
    p_tier.add_argument("--output", default="data/curated",
                        help="output directory")
    p_tier.add_argument("--dict", default="data/cache/cpe_dictionary.jsonl.gz",
                        help="local dictionary snapshot; pass '' to skip "
                             "the contrast")
    p_tier.set_defaults(func=cmd_tier)

    p_spl = sub.add_parser(
        "split",
        help="product-disjoint benchmark_gold/test/train splits over the "
             "tiered catalog (step 5 of the curation plan)")
    p_spl.add_argument("--tier-a", default="data/curated/catalog_tier_a.csv",
                       dest="tier_a")
    p_spl.add_argument("--tier-b", default="data/curated/catalog_tier_b.csv",
                       dest="tier_b")
    p_spl.add_argument("--output", default="data/curated",
                       help="output directory (splits/ + MANIFEST.md)")
    p_spl.add_argument("--seed", type=int, default=20260804)
    p_spl.add_argument("--fractions", default=None,
                       help="benchmark_gold,test,train (default 0.1,0.1,0.8)")
    p_spl.set_defaults(func=cmd_split)

    p_ben = sub.add_parser(
        "bench",
        help="Phase-7 benchmark: extraction modes x models over a gold "
             "set (resumable; one directory per combo)")
    p_ben.add_argument("--input", default="data/gold/cpes_rasa_vpv_1k.csv",
                       help="gold CSV (title,annotated_title)")
    p_ben.add_argument("--output", default="out/bench",
                       help="output directory")
    p_ben.add_argument("--models", required=True,
                       help="comma-separated model keys (as served by the "
                            "provider, e.g. LM Studio keys)")
    p_ben.add_argument("--modes", default="single,per-field",
                       help="comma-separated: single, per-field")
    p_ben.add_argument("--provider", default="lmstudio",
                       choices=["anthropic", "openai", "lmstudio", "mock",
                                "replay"])
    p_ben.add_argument("--dict", default="data/cache/cpe_dictionary.jsonl.gz",
                       help="local dictionary snapshot ('' to disable)")
    p_ben.add_argument("--offline", action="store_true",
                       help="never hit the NVD API on dictionary misses")
    p_ben.add_argument("--limit", type=int, default=None,
                       help="only the first N titles (smoke runs)")
    p_ben.add_argument("--cache", default=None,
                       help="path to the NVD JSON cache")
    p_ben.add_argument("--no-reasoning", action="store_true",
                       dest="no_reasoning",
                       help="send {\"reasoning\": \"off\"} to the endpoint "
                            "(LM Studio); models that reject the field "
                            "fall back automatically. Reasoning-on wastes "
                            "~5x latency and can eat the whole max_tokens "
                            "budget thinking (empty content -> row error)")
    p_ben.set_defaults(func=cmd_bench)

    p_tit = sub.add_parser(
        "titles",
        help="extract deduplicated free-text titles from a raw SCCM "
             "export (input prep for the Phase-7 mass run)")
    p_tit.add_argument("--input", required=True, help="raw export CSV")
    p_tit.add_argument("--output", required=True,
                       help="output titles CSV (one per row)")
    p_tit.add_argument("--cols", required=True,
                       help="comma-separated columns composing the title, "
                            "e.g. CompanyName,ProductName,ProductVersion "
                            "or ProductName00")
    p_tit.add_argument("--version-col", default=None, dest="version_col",
                       help="version column, appended only when not "
                            "already inside the composed title")
    p_tit.add_argument("--sep", default=",", help="input delimiter")
    p_tit.add_argument("--keep-noise", action="store_true",
                       dest="keep_noise",
                       help="keep KB/hotfix/language-pack noise")
    p_tit.set_defaults(func=cmd_titles)

    p_smp = sub.add_parser(
        "sample",
        help="WP3: stratified annotation queue (~n-random + ~n-hard) from "
             "a titles CSV, pre-annotated with the dictionary's clean+Dice "
             "suggestion — no LLM, deterministic (spec #5, title_features)")
    p_smp.add_argument("--input", required=True,
                       help="titles CSV (cpegen titles/inventory output)")
    p_smp.add_argument("--output", required=True,
                       help="output queue CSV (annotation-ready)")
    p_smp.add_argument("--origin", required=True,
                       help="origin name for this queue (rawTFM, rawPC...)")
    p_smp.add_argument("--seed", type=int, default=20260813,
                       help="RNG seed for the stratified draw (default "
                            "20260813, WP3)")
    p_smp.add_argument("--n-random", type=int, default=70, dest="n_random")
    p_smp.add_argument("--n-hard", type=int, default=30, dest="n_hard")
    p_smp.add_argument("--dict", default=None,
                       help="local CPE dictionary snapshot for the "
                            "pre-annotation suggestion (optional; without "
                            "it the queue still has features, no hints)")
    p_smp.set_defaults(func=cmd_sample)

    p_rev = sub.add_parser(
        "review",
        help="WP3/Fase A: local web UI (stdlib http.server, 127.0.0.1) to "
             "annotate a 'cpegen sample' queue CSV - same columns in and "
             "out, RASA-bracket gold format, identity + timestamp on every "
             "verdict, incremental atomic saves (decision 2026-08-14)")
    p_rev.add_argument("--queue", required=True,
                       help="annotation queue CSV (cpegen sample output)")
    p_rev.add_argument("--identity", required=True,
                       help="reviewer identity recorded on every verdict "
                            "(spec 6.4)")
    p_rev.add_argument("--port", type=int, default=8765)
    p_rev.add_argument("--output", default=None,
                       help="write verdicts to a separate CSV instead of "
                            "updating the queue in place")
    p_rev.add_argument("--terms", default=None,
                       help="typeahead sidecar (default: data/cache/"
                            "cpe_terms.json.gz; auto-built from --dict if "
                            "missing)")
    p_rev.add_argument("--dict", default=None,
                       help="dictionary snapshot to auto-build the "
                            "typeahead sidecar from (default: data/cache/"
                            "cpe_dictionary.jsonl.gz)")
    p_rev.add_argument("--motherhacker-dict", default=None,
                       dest="motherhacker_dict",
                       help="MotherHacker community custom-dictionary CSV "
                            "that the 'Add to dictionary' action (point 4, "
                            "target 'MotherHacker') writes NIE candidates "
                            "to (WP5; default data/dictionaries/"
                            "motherhacker.csv)")
    p_rev.add_argument("--custom-dict-dir", default=None,
                       dest="custom_dict_dir",
                       help="directory for per-client custom-dictionary "
                            "CSVs minted by the 'Add to dictionary' action "
                            "when given a target other than 'MotherHacker' "
                            "(WP5; default data/dictionaries/custom/)")
    p_rev.add_argument("--assist-provider", default=None,
                       dest="assist_provider",
                       choices=["anthropic", "openai", "lmstudio", "mock",
                                "replay"],
                       help="enable the 'Advanced review' wizard's LLM "
                            "helper with this extractor provider (one call "
                            "per title, memoised; entities are revalidated "
                            "by the notary and never auto-filled). Default: "
                            "off - local helpers only (decision 2026-08-21)")
    p_rev.add_argument("--assist-model", default=None, dest="assist_model",
                       help="model name for --assist-provider (provider "
                            "default when omitted)")
    p_rev.set_defaults(func=cmd_review)

    p_esc = sub.add_parser(
        "escalate",
        help="cascade: re-run the non-M1x tail of a results.csv with a "
             "bigger model and merge (decision 2026-08-05)")
    p_esc.add_argument("--input", required=True,
                       help="fast-pass results.csv")
    p_esc.add_argument("--output", required=True, help="output directory")
    p_esc.add_argument("--model", required=True,
                       help="big model key (e.g. qwen3-8b)")
    p_esc.add_argument("--provider", default="lmstudio",
                       choices=["anthropic", "openai", "lmstudio", "mock",
                                "replay"])
    p_esc.add_argument("--dict", default="data/cache/cpe_dictionary.jsonl.gz")
    p_esc.add_argument("--offline", action="store_true")
    p_esc.add_argument("--cache", default=None)
    p_esc.add_argument("--limit", type=int, default=None)
    p_esc.set_defaults(func=cmd_escalate)

    p_rec = sub.add_parser(
        "reclassify",
        help="re-run dictionary lookup + M1-M3 classification over an "
             "existing results.csv without re-extracting (matcher or "
             "dictionary fixes should not cost GPU hours)")
    p_rec.add_argument("--input", required=True,
                       help="results.csv from a previous run")
    p_rec.add_argument("--output", required=True, help="output directory")
    p_rec.add_argument("--dict", default="data/cache/cpe_dictionary.jsonl.gz")
    p_rec.add_argument("--ranges", default=None,
                       help="version-range sidecar (see 'cpegen dict "
                            "--build-ranges'); enables version_source")
    p_rec.add_argument("--motherhacker-dict", default=None,
                       dest="motherhacker_dict",
                       help="MotherHacker community custom-dictionary CSV "
                            "(NIE records; WP2)")
    p_rec.add_argument("--custom-dict", default=None, dest="custom_dict",
                       help="per-origin custom-dictionary CSV (NIE "
                            "records; WP2)")
    p_rec.add_argument("--origin", default="",
                       help="name of the origin owning --custom-dict "
                            "(reported as dictionary_source)")
    p_rec.add_argument("--offline", action="store_true")
    p_rec.add_argument("--cache", default=None)
    p_rec.set_defaults(func=cmd_reclassify)

    p_vul = sub.add_parser(
        "vulns",
        help="check pipeline results against CVE vulnerable configurations "
             "(NVD CVE API 2.0)")
    p_vul.add_argument("--input", required=True,
                       help="results.csv produced by 'cpegen run'")
    p_vul.add_argument("--output", default="out/vulns.csv",
                       help="output CSV with CVEs per CPE")
    p_vul.add_argument("--rules", default="M1,M1A",
                       help="comma-separated match rules to check (default M1,M1A)")
    p_vul.add_argument("--offline", action="store_true",
                       help="never hit the NVD API; use only the local cache")
    p_vul.add_argument("--cache", default=None,
                       help="path to the CVE JSON cache")
    p_vul.set_defaults(func=cmd_vulns)


def main(argv: list[str] | None = None) -> int:
    """Alias entry point (D-8): delegates to the single cpeops parser."""
    from cpeops.cli import main as unified_main
    return unified_main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
