"""``cpeops`` — command line of the operating layer (ARCHITECTURE.md §2.2, §12).

Session 1 subcommands:

    cpeops tracker --render [--out data/tracker.md]
    cpeops tracker --add "<input>" --origin <name> [--kind title]
    cpeops tracker --set-state <input_id> --to <STATE> --identity <who> --reason <why>
    cpeops ingest --migrate-nie [--csv data/dictionaries/motherhacker.csv]
                                [--out dictionaries/custom/motherhacker.jsonl] [--force]
    cpeops audit --integrity [--official] [--out report.md]

Session 2 subcommands:

    cpeops enrich --l2 (<input_id> | --all-pending) --identity <who> [--urls U ...]
                  [--provider-config config/providers.yml] [--provider NAME] [--model ID]
                  [--replay capture.json] [--capture capture.json]
    cpeops jobs [--running] [--since 24h] [--record <input_id>]
    cpeops usage [--since 24h|7d] [--by provider|task|origin] [--origin NAME]

Session 3 subcommands:

    cpeops resolve (<input_id> | --all-pending) --identity <who> [--query-mode auto|title|entities|both]
                   [--reopen] [--provider-config config/providers.yml]
    cpeops batch [--input <csv|jsonl> --origin <name>] [--records ID ...] --stage l0|l1|l2 [--limit N]
                 [--reopen] [--identity <who>] [--batch-id ID] [--query-mode …] [--entities-source S]
                 [--no-capture] [--render-every N] [--provider NAME] [--model ID] [--replay F]
    cpeops export --results <out.csv> [--origin NAME] [--state STATE ...]
    cpeops enrich --l2 … now ends with resolve-again (§4.5); ``--no-resolve`` skips it.

Session 4b subcommands:

    cpeops enrich --l1 (<input_id> | --all-pending) --identity <who>
                  [--provider-config config/providers.yml] [--replay capture.json]
    cpeops batch … --stage l1 now supports ``search.provider: brave|serpapi``
                  (previously ``replay`` only).

Session 4c subcommands:

    cpeops search --import <hits.json> --input-id <id> --identity <who>
                  [--engine <name>] [--capture capture.json]
    cpeops enrich --l1 / cpeops batch … --stage l1 now support
                  ``search.provider: session`` (cache-only: L1 never
                  searches itself, only reads what ``search --import`` wrote).

Global: ``--root`` (repository: templates/, lib/schemas/, config/) and
``--data`` (records, history, tracker, dictionaries; defaults to root).
``<root>/.env`` is loaded into the environment (never overriding it,
values never printed; ``--no-dotenv`` skips) — decision 2026-08-24.
Every command exits 1 and writes nothing when it has nothing to do.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

from cpegen.dictionary import LocalDictionary

from . import __version__
from .config import ConfigError, Paths, env_name_for_display, load_dotenv, load_settings, load_thresholds
from .dictionaries import CustomDictionaryError, load_custom_schema, migrate_nie
from .integrity import run as run_integrity
from .jobs import JobError, JobStore, parse_since, render_jobs, render_usage
from .records import RecordError, RecordStore, new_record, atomic_write_text
from .states import ENRICHABLE_STATES, StateMachine, StatesError
from .tracker import Tracker, TrackerError, TransitionRefused, write_tracker


class CliError(SystemExit):
    def __init__(self, message: str, code: int = 1):
        print(f"cpeops: {message}", file=sys.stderr)
        super().__init__(code)


def _paths(args) -> Paths:
    try:
        return Paths.at(args.root, args.data)
    except ConfigError as exc:
        raise CliError(str(exc))


def _machine(paths: Paths) -> StateMachine:
    try:
        return StateMachine.load(paths.states_yml)
    except (StatesError, OSError) as exc:
        raise CliError(f"states.yml: {exc}")


def _store(paths: Paths) -> RecordStore:
    if not paths.record_schema.is_file():
        raise CliError(f"missing schema {paths.record_schema}")
    return RecordStore.open(paths.records_dir, paths.record_schema)


# --------------------------------------------------------------- tracker

def cmd_tracker(args) -> int:
    paths = _paths(args)
    machine = _machine(paths)
    store = _store(paths)
    thresholds = load_thresholds(paths)

    if args.add:
        record = new_record(args.add, origin=args.origin or "", input_kind=args.kind)
        if store.exists(record["input_id"]):
            raise CliError(f"record {record['input_id']} already exists for this input")
        path = store.save(record)
        print(f"{record['input_id']}\tPENDING\t{path}")
        return 0

    if args.set_state:
        tracker = Tracker(store, machine, paths.history, thresholds)
        try:
            record = store.load(args.set_state)
            tracker.transition(record, args.to, actor=args.actor, identity=args.identity,
                               reason=args.reason, ctx={"reopen": args.reopen})
        except (RecordError, TransitionRefused) as exc:
            raise CliError(str(exc))
        print(f"{record['input_id']}\t{record['state']}")
        return 0

    if args.render:
        out = Path(args.out) if args.out else paths.tracker_md
        try:
            text = write_tracker(out, store.iter_records(), machine,
                                 calibrated=thresholds.calibrated)
        except (TrackerError, RecordError) as exc:
            raise CliError(str(exc))
        print(f"rendered {len(store)} records -> {out}")
        if args.print:
            sys.stdout.write(text)
        return 0

    raise CliError("tracker: nothing to do (--render | --add | --set-state)")


# ---------------------------------------------------------------- ingest

def cmd_ingest(args) -> int:
    from .ingest import IngestError, ingest_record

    paths = _paths(args)
    if args.migrate_nie:
        csv_path = Path(args.csv) if args.csv else paths.nie_csv
        out = Path(args.out) if args.out else paths.custom_dir / "motherhacker.jsonl"
        schema = load_custom_schema(paths.custom_schema)
        try:
            rel = csv_path.resolve().relative_to(paths.data_root).as_posix()
        except ValueError:
            rel = csv_path.name
        try:
            entries = migrate_nie(csv_path, out, schema, force=args.force, origin=args.origin,
                                  migrated_from=rel)
        except CustomDictionaryError as exc:
            raise CliError(str(exc))
        print(f"migrated {len(entries)} NIE rows: {csv_path} -> {out}")
        for e in entries:
            print(f"  {e['cpeNameId']}\t{e['cpeName']}")
        return 0

    if not args.all_validated and not args.input_ids:
        raise CliError("ingest: give --all-validated or one or more INPUT_ID, or --migrate-nie")
    machine = _machine(paths)
    store = _store(paths)
    thresholds = load_thresholds(paths)
    settings = load_settings(paths, args.provider_config)
    for w in settings.warnings:
        print(f"cpeops: {w}", file=sys.stderr)
    tracker = Tracker(store, machine, paths.history, thresholds)
    schema = load_custom_schema(paths.custom_schema)
    origin = args.origin or "motherhacker"
    out = Path(args.out) if args.out else None
    official = None
    if args.official:
        snapshot = settings.official_snapshot(paths)
        if snapshot is not None and snapshot.is_file():
            official = LocalDictionary.load(snapshot, build_index=False)

    if args.input_ids:
        try:
            records = [store.load(i) for i in args.input_ids]
        except RecordError as exc:
            raise CliError(str(exc))
    else:
        records = [r for r in store.iter_records() if r.get("state") == "VALIDATED"]
    if not records:
        raise CliError("ingest: no VALIDATED records selected")

    ok = 0
    for record in records:
        try:
            result = ingest_record(record, paths=paths, settings=settings, tracker=tracker, schema=schema,
                                   origin=origin, out=out, official=official, dry_run=args.dry_run)
        except IngestError as exc:
            print(f"{record['input_id']}\tfailed\t{exc}", file=sys.stderr)
            continue
        status = "ok" if result.ok else "failed"
        print(f"{result.input_id}\t{status}\t{result.message}")
        if result.ok:
            ok += 1
    if ok == 0:
        raise CliError("ingest: zero records published")
    return 0


# ----------------------------------------------------------------- audit

def cmd_audit(args) -> int:
    paths = _paths(args)
    if not args.integrity:
        raise CliError("audit: only --integrity is implemented in this session")
    machine = _machine(paths)
    store = _store(paths)
    settings = load_settings(paths, args.config)
    for w in settings.warnings:
        print(f"cpeops: {w}", file=sys.stderr)
    custom_paths = settings.custom_dictionaries(paths)
    official = None
    if args.official:
        snapshot = settings.official_snapshot(paths)
        if snapshot is None or not snapshot.is_file():
            raise CliError(f"--official: snapshot not found ({snapshot})")
        official = LocalDictionary.load(snapshot, build_index=False)
    present = [p for p in custom_paths if p.is_file()]
    if len(store) == 0 and not present:
        raise CliError("nothing to audit: no records and no custom dictionary present")
    jobs = JobStore.open(paths, settings.policy)
    report = run_integrity(store, machine, paths.history, custom_paths,
                           load_custom_schema(paths.custom_schema), official, jobs=jobs,
                           data_root=paths.data_root)
    text = report.to_markdown()
    if args.out:
        atomic_write_text(Path(args.out), text)
    sys.stdout.write(text)
    return 0 if report.ok else 1



def _aggregators(paths, settings):
    """``config/aggregators.txt`` (§4.3). Missing file = a hard error: an
    empty list would let an aggregator domain become a vendor candidate."""
    from .search.base import load_aggregators
    try:
        return load_aggregators(paths.under_root(settings.search.aggregators_file))
    except FileNotFoundError as exc:
        raise CliError(str(exc))


def _l1_factory(args, paths, store, tracker, jobs, settings, thresholds, aggregators, *,
                needed: bool, capture=None):
    """Build the ``(trigger) -> L1Runner`` factory the batch runner needs,
    or ``None`` when L1 is not requested or not wired.

    ``needed`` is what the run actually asks for (``--stage l1`` or
    ``policy.auto_enrich`` naming l1): a configured ``search.provider``
    that no stage of this run uses must never make the run fail.

    ``search.provider: replay`` wires the offline backend (``--replay``);
    ``brave`` / ``serpapi`` (session 4b) wire the live client with the key
    read from ``$<search.api_key_env>`` — never from the config file — and
    an on-disk :class:`cpeops.search.cache.FileSearchCache`. ``session``
    (session 4c, 2026-08-25) wires :class:`cpeops.search.session.SessionSearch`,
    which never itself searches: L1 runs from the on-disk cache only, and a
    cache miss becomes ``status: unavailable`` — the same seam, the same
    cache, but the search behind a cache hit was recorded by the
    interactive session's own tools via ``cpeops search --import``, never
    a live call from this factory. A configured provider this run does not
    recognise is an explicit error rather than a silent no-op."""
    from .enrich.l1 import L1Config, L1Runner
    from .search.base import ReplaySearch
    from .search.cache import FileSearchCache

    search_cfg = settings.search
    if not needed:
        return None
    if not search_cfg.enabled and not args.replay:
        return None
    # The on-disk cache is used on every path, replay included: the record's
    # ``enrichment.l1.cache`` must point at a real §6.3 file (audit
    # ``search_cache_valid``) and L2 reads the URLs from it — otherwise a
    # replayed L1 would leave L2 input-only and the prompt sha1 would differ
    # from the live run (found 2026-08-25 while preparing session 4c).
    cache = FileSearchCache(paths.under_data(search_cfg.cache_dir), ttl_days=search_cfg.ttl_days)
    if args.replay or search_cfg.provider == "replay":
        from .providers import ProviderError, ReplayProvider
        if not args.replay:
            raise CliError("search.provider = replay needs --replay <capture.json>")
        try:
            provider = ReplaySearch(ReplayProvider(args.replay).search_records())
        except ProviderError as exc:
            raise CliError(f"batch: {exc}")
    elif search_cfg.provider in ("brave", "serpapi"):
        if not search_cfg.api_key_env:
            raise CliError(f"search.provider = {search_cfg.provider}: search.api_key_env is "
                           f"required (the key itself never lives in providers.yml)")
        api_key = os.environ.get(search_cfg.api_key_env)
        if not api_key:
            raise CliError(f"search.provider = {search_cfg.provider}: "
                           f"${env_name_for_display(search_cfg.api_key_env)} is not set")
        if search_cfg.provider == "brave":
            from .search.brave import BraveSearch
            provider = BraveSearch(api_key=api_key, max_results=search_cfg.max_results)
        else:
            from .search.serpapi import SerpApiSearch
            provider = SerpApiSearch(api_key=api_key, max_results=search_cfg.max_results)
    elif search_cfg.provider == "session":
        from .search.session import SessionSearch
        provider = SessionSearch()
        print("cpeops: search.provider = session — L1 runs from the on-disk cache only "
              "(cache-only); record a search first with `cpeops search --import`",
              file=sys.stderr)
    else:
        raise CliError(f"search.provider = {search_cfg.provider}: unsupported; use brave, "
                       f"serpapi, session, --replay <capture.json>, or set search.provider: none")
    config = L1Config.from_settings(search_cfg, thresholds, max_urls=settings.fetch.max_urls,
                                    allow_aggregator_urls=settings.fetch.allow_non_vendor_domains)

    def factory(trigger):
        return L1Runner(paths, store, tracker, jobs, provider, cache, config, trigger=trigger,
                        thresholds=thresholds, aggregators=aggregators, capture=capture)

    return factory


SESSION_IDENTITY_RE = re.compile(r"^[A-Za-z0-9_./-]+$")


def cmd_search(args) -> int:
    """``cpeops search --import`` (session 4c, decision 2026-08-25): the
    interactive session searched with its own tools outside L1 entirely —
    this command is the only way those hits enter the pipeline. It reads a
    JSON list of hits, builds the §6.3 record from the existing input
    record's own text (never a free-string query — §4.3 "the query is
    built from the record"), validates it exactly as a live provider's
    result is validated, and writes it through the same
    :class:`cpeops.search.cache.FileSearchCache` a Brave/SerpApi run
    would. From here L1 (``search.provider: session``), L2, resolve-again,
    replay and ``audit --integrity`` cannot tell this cache entry apart
    from one a live provider wrote."""
    from .enrich.l1 import build_query
    from .providers import ReplayCapture
    from .search.base import SearchHit, SearchResult, search_record_errors
    from .search.cache import FileSearchCache

    paths = _paths(args)
    if not args.import_:
        raise CliError("search: give --import <hits.json>")
    if not args.input_id:
        raise CliError("search --import: --input-id is required (the query is the "
                       "record's input, never a free string)")
    identity = (args.identity or "").strip()
    if not identity:
        raise CliError("search --import: --identity is required")
    if not SESSION_IDENTITY_RE.match(identity):
        raise CliError("search --import: --identity must match [A-Za-z0-9_./-]+ "
                       "(stamped into the cache record as provider: session:<identity>)")

    store = _store(paths)
    try:
        record = store.load(args.input_id)
    except RecordError as exc:
        raise CliError(f"search --import: {exc}")

    settings = load_settings(paths, args.provider_config)
    for w in settings.warnings:
        print(f"cpeops: {w}", file=sys.stderr)

    hits_path = Path(args.import_)
    try:
        raw = json.loads(hits_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CliError(f"search --import: cannot read {hits_path}: {exc}")
    if not isinstance(raw, list) or not raw:
        raise CliError("search --import: hits file must be a non-empty JSON list "
                       "of {title, url, snippet, rank?}")
    hits: list[SearchHit] = []
    for n, hit in enumerate(raw):
        if (not isinstance(hit, dict) or not str(hit.get("title") or "").strip()
                or not str(hit.get("url") or "").strip()):
            raise CliError(f"search --import: hits[{n}] needs a non-empty title and url")
        rank = hit.get("rank")
        if rank is None:
            rank_val = n + 1
        else:
            try:
                rank_val = int(rank)
            except (TypeError, ValueError):
                raise CliError(f"search --import: hits[{n}].rank must be an integer")
        hits.append(SearchHit(title=str(hit["title"]), url=str(hit["url"]),
                              snippet=str(hit.get("snippet") or ""), rank=rank_val))

    query = build_query(record)
    result = SearchResult(query=query, provider=f"session:{identity}", results=hits)
    cache_record = result.to_record(settings.search.ttl_days)
    if args.engine:
        cache_record["engine"] = str(args.engine)
    errors = search_record_errors(cache_record)
    if errors:
        raise CliError(f"search --import: {'; '.join(errors)}")

    cache = FileSearchCache(paths.under_data(settings.search.cache_dir),
                            ttl_days=settings.search.ttl_days)
    try:
        path = cache.put(args.input_id, cache_record)
    except ValueError as exc:
        raise CliError(f"search --import: {exc}")
    if args.capture:
        ReplayCapture(args.capture, provider=f"session:{identity}", model="",
                      task="search-import").add_search(args.input_id, cache_record)
        print(f"capture written: {args.capture}")
    print(str(path))
    return 0


# ---------------------------------------------------------------- enrich

def cmd_enrich(args) -> int:
    from .enrich.l2 import L2Config, L2Runner
    from .fetch import FetchCache, Fetcher, ReplayFetcher
    from .providers import ProviderError, ReplayCapture, provider_for_task

    paths = _paths(args)
    if not args.l1 and not args.l2:
        raise CliError("enrich: give --l1 or --l2")
    if not args.input_id and not args.all_pending:
        raise CliError("enrich: give an <input_id> or --all-pending")
    identity = (args.identity or "").strip()
    if not identity:
        raise CliError("enrich: --identity is required (jobs are human-triggered)")
    machine = _machine(paths)
    store = _store(paths)
    thresholds = load_thresholds(paths)
    settings = load_settings(paths, args.provider_config)
    for w in settings.warnings:
        print(f"cpeops: {w}", file=sys.stderr)
    policy = settings.policy
    jobs = JobStore.open(paths, policy)
    swept = jobs.sweep_stale()
    if swept:
        print(f"cpeops: {len(swept)} stale job(s) marked failed: timeout", file=sys.stderr)
    tracker = Tracker(store, machine, paths.history, thresholds)

    if args.l1:
        aggregators = _aggregators(paths, settings)
        # The capture records the search too (``search`` section), so a
        # later ``--replay`` reproduces L1 offline — same file as --l2's.
        l1_capture = None
        if args.capture:
            l1_capture = ReplayCapture(args.capture, provider=settings.search.provider or "",
                                       model="", task="enrich-l1")
        l1_factory = _l1_factory(args, paths, store, tracker, jobs, settings, thresholds,
                                 aggregators, needed=True, capture=l1_capture)
        if l1_factory is None:
            raise CliError("enrich --l1: search.provider is 'none'; set it in providers.yml "
                           "(brave/serpapi) or pass --replay <capture.json>")
        runner = l1_factory({"kind": "human", "identity": identity})
        if args.input_id:
            try:
                records = [store.load(args.input_id)]
            except RecordError as exc:
                raise CliError(str(exc))
        else:
            records = [r for r in store.iter_records() if r.get("state") in ENRICHABLE_STATES]
        processed = 0
        for record in records:
            if record.get("state") not in ENRICHABLE_STATES:
                raise CliError(f"{record['input_id']}: L1 runs on {'/'.join(ENRICHABLE_STATES)}, "
                               f"record is {record.get('state')}")
            try:
                outcome = runner.enrich_record(record)
            except (TransitionRefused, RecordError, JobError) as exc:
                raise CliError(str(exc))
            # TODO(4b-ambiguity): the contract does not say whether a
            # "skipped" (nothing askable) record counts toward "zero
            # records processed" for the exit code; narrowest reading,
            # mirroring --l2's "nothing missing" line, is that it does not.
            if outcome.status == "skipped":
                print(f"{record['input_id']}	{record['state']}	nothing askable "
                      f"(vendor/product already settled)")
                continue
            processed += 1
            print(f"{record['input_id']}	{outcome.status}	{outcome.vendor or ''}	"
                  f"{outcome.product or ''}	{len(outcome.urls)}	{outcome.job_id}")
        if processed == 0:
            raise CliError("enrich --l1: zero records processed (nothing PENDING/UNRESOLVED/"
                           "UNVERIFIED with an askable vendor/product)")
        if l1_capture is not None:
            print(f"capture written: {l1_capture.path}")
        return 0

    try:
        provider, task = provider_for_task(settings, "enrich-l2", provider_override=args.provider,
                                           model_override=args.model, replay_path=args.replay)
    except (ProviderError, ConfigError) as exc:
        raise CliError(f"enrich: {exc}")
    for w in provider.warnings:
        print(f"cpeops: {w}", file=sys.stderr)
    fetch_cfg = settings.fetch
    if args.replay:
        fetcher = ReplayFetcher(provider.fetch_records())
    else:
        fetcher = Fetcher(FetchCache(paths.under_data(fetch_cfg.cache_dir)),
                          timeout_s=fetch_cfg.timeout_s, user_agent=fetch_cfg.user_agent)
    capture = None
    if args.capture:
        capture = ReplayCapture(args.capture, provider=task.provider, model=task.model or "",
                                task=task.name)
    config = L2Config.from_settings(thresholds, task.retries,
                                    prompt_max_tokens=fetch_cfg.max_tokens,
                                    max_urls=fetch_cfg.max_urls)
    l0 = None
    if not args.no_resolve:
        from .resolve import L0Runner, build_loader
        l0 = L0Runner(paths, store, tracker, jobs,
                      build_loader(paths, settings, on_step=lambda step: print(f"cpeops: {step} …", file=sys.stderr)),
                      thresholds, trigger={"kind": "human", "identity": identity})
    try:
        runner = L2Runner(paths, store, tracker, jobs, provider, fetcher, config,
                          identity=identity, thresholds=thresholds,
                          aggregators=_aggregators(paths, settings),
                          allow_aggregator_urls=fetch_cfg.allow_non_vendor_domains,
                          capture=capture,
                          resolve_again=(lambda rec: _resolve_again(l0, rec)) if l0 is not None else None)
    except (FileNotFoundError, ValueError) as exc:
        raise CliError(f"enrich: {exc}")

    if args.input_id:
        try:
            records = [store.load(args.input_id)]
        except RecordError as exc:
            raise CliError(str(exc))
    else:
        records = [r for r in store.iter_records() if r.get("state") in ENRICHABLE_STATES]
    urls = list(args.urls or [])
    if len(urls) > fetch_cfg.max_urls:
        print(f"cpeops: fetch.max_urls = {fetch_cfg.max_urls}; extra URLs ignored", file=sys.stderr)
    processed = 0
    for record in records:
        if record.get("state") not in ENRICHABLE_STATES:
            raise CliError(f"{record['input_id']}: L2 runs on {'/'.join(ENRICHABLE_STATES)}, "
                           f"record is {record.get('state')}")
        try:
            # No --urls: use whatever L1 found for the record (§4.3).
            outcomes = runner.enrich_record(record, urls or None)
        except (TransitionRefused, RecordError, JobError) as exc:
            raise CliError(str(exc))
        if not outcomes:
            print(f"{record['input_id']}	{record['state']}	nothing missing (vendor/product/part all set)")
            continue
        processed += 1
        for o in outcomes:
            detail = o.value if o.value is not None else (o.error or "")
            conf = "" if o.confidence is None else f"	{o.confidence:.2f}"
            print(f"{record['input_id']}	{o.component}	{o.status}	{detail}{conf}	{o.job_id}")
        print(f"{record['input_id']}	{record['state']}	{record.get('state_reason') or ''}")
    if processed == 0:
        raise CliError("enrich: zero records processed (nothing PENDING/UNRESOLVED/UNVERIFIED "
                       "with an askable component)")
    for w in provider.warnings:
        print(f"cpeops: {w}", file=sys.stderr)
    if capture is not None:
        print(f"capture written: {capture.path}")
    return 0


def _resolve_again(l0, record):
    """The automatic tail of L2 (§4.5): L0 in ``entities`` mode over the
    enriched triple. Refusals are reported, never fatal."""
    from .resolve import ResolveError
    try:
        o = l0.resolve(record, query_mode="entities")
    except (TransitionRefused, ResolveError, RecordError, JobError) as exc:
        print(f"{record['input_id']}	resolve-again	refused	{exc}", file=sys.stderr)
        return None
    print(f"{record['input_id']}	resolve-again	{o.lookup_source or 'miss'}/{o.decision or '-'}	"
          f"{o.rule or ''}	{o.state_after}	{o.reason or ''}	{o.cpe or ''}	{o.job_id}")
    return o


# --------------------------------------------------------------- resolve

def cmd_resolve(args) -> int:
    from .resolve import L0Runner, ResolveError, build_loader

    paths = _paths(args)
    if not args.input_id and not args.all_pending:
        raise CliError("resolve: give an <input_id> or --all-pending")
    identity = (args.identity or "").strip()
    if not identity:
        raise CliError("resolve: --identity is required (jobs are human-triggered)")
    machine = _machine(paths)
    store = _store(paths)
    thresholds = load_thresholds(paths)
    settings = load_settings(paths, args.provider_config)
    for w in settings.warnings:
        print(f"cpeops: {w}", file=sys.stderr)
    jobs = JobStore.open(paths, settings.policy)
    swept = jobs.sweep_stale()
    if swept:
        print(f"cpeops: {len(swept)} stale job(s) marked failed: timeout", file=sys.stderr)
    tracker = Tracker(store, machine, paths.history, thresholds)
    loader = build_loader(paths, settings, on_step=lambda step: print(f"cpeops: {step} …", file=sys.stderr))
    runner = L0Runner(paths, store, tracker, jobs, loader, thresholds,
                      trigger={"kind": "human", "identity": identity})
    if args.input_id:
        try:
            records = [store.load(args.input_id)]
        except RecordError as exc:
            raise CliError(str(exc))
    else:
        wanted = ("PENDING", "UNRESOLVED", "UNVERIFIED", "RESOLVED") if args.reopen else ("PENDING",)
        records = [r for r in store.iter_records() if r.get("state") in wanted]
    processed = 0
    for record in records:
        try:
            o = runner.resolve(record, query_mode=args.query_mode, reopen=args.reopen)
        except (TransitionRefused, ResolveError, RecordError, JobError) as exc:
            if args.input_id:
                raise CliError(str(exc))
            print(f"{record['input_id']}	skipped	{exc}", file=sys.stderr)
            continue
        processed += 1
        print(f"{record['input_id']}	{o.query_mode}	{o.lookup_source or 'miss'}/{o.decision or '-'}	"
              f"{o.rule or ''}	{o.state_after}	{o.reason or ''}	{o.cpe or ''}	{o.job_id}"
              + (f"	{o.note}" if o.note else ""))
    if processed == 0:
        raise CliError("resolve: zero records processed")
    return 0


# --------------------------------------------------------------- generate

def cmd_generate(args) -> int:
    from .generate import GenerateError, case_for, run as generate_run
    from .providers import ConfigError as _CE, ProviderError, provider_for_task
    from .resolve import build_loader

    paths = _paths(args)
    if not args.input_id and not args.all_pending:
        raise CliError("generate: give an <input_id> or --all-pending")
    identity = (args.identity or "").strip()
    if not identity:
        raise CliError("generate: --identity is required (jobs are human-triggered)")
    machine = _machine(paths)
    store = _store(paths)
    thresholds = load_thresholds(paths)
    settings = load_settings(paths, args.provider_config)
    for w in settings.warnings:
        print(f"cpeops: {w}", file=sys.stderr)
    jobs = JobStore.open(paths, settings.policy)
    tracker = Tracker(store, machine, paths.history, thresholds)
    loader = build_loader(paths, settings, on_step=lambda step: print(f"cpeops: {step} ...", file=sys.stderr))

    if args.input_id:
        try:
            records = [store.load(args.input_id)]
        except RecordError as exc:
            raise CliError(str(exc))
    else:
        records = [r for r in store.iter_records() if r.get("state") == "PENDING"]
    if not records:
        raise CliError("generate: zero PENDING records selected")

    provider_b = provider_c = None
    processed = 0
    for record in records:
        index = loader.for_origin(record.get("origin"))
        decision = case_for(record, index)
        provider = None
        if decision.case == "B":
            if provider_b is None:
                try:
                    provider_b, _ = provider_for_task(settings, "generate-b", replay_path=args.replay)
                except (ProviderError, _CE) as exc:
                    if args.input_id:
                        raise CliError(str(exc))
                    print(f"{record['input_id']}\tskipped\t{exc}", file=sys.stderr)
                    continue
            provider = provider_b
        elif decision.case == "C":
            if provider_c is None:
                try:
                    provider_c, _ = provider_for_task(settings, "generate-c", replay_path=args.replay)
                except (ProviderError, _CE) as exc:
                    if args.input_id:
                        raise CliError(str(exc))
                    print(f"{record['input_id']}\tskipped\t{exc}", file=sys.stderr)
                    continue
            provider = provider_c
        try:
            outcome = generate_run(record, index, tracker, identity=identity, provider=provider, jobs=jobs)
        except (GenerateError, TransitionRefused) as exc:
            if args.input_id:
                raise CliError(str(exc))
            print(f"{record['input_id']}\tskipped\t{exc}", file=sys.stderr)
            continue
        processed += 1
        print(f"{record['input_id']}\t{outcome.get('case')}\t{outcome.get('state')}\t{outcome.get('reason')}")
    if processed == 0:
        raise CliError("generate: zero records processed")
    return 0


# ----------------------------------------------------------------- batch

def cmd_batch(args) -> int:
    from .batch import BatchError, BatchRunner, default_batch_id, load_inputs
    from .enrich.l2 import L2Config, L2Runner
    from .fetch import FetchCache, Fetcher, ReplayFetcher
    from .providers import ProviderError, ReplayCapture, provider_for_task
    from .resolve import L0Runner, build_loader

    paths = _paths(args)
    if not args.input and not args.records:
        raise CliError("batch: give --input <csv|jsonl> --origin <name> and/or --records <ids>")
    if args.input and not args.origin:
        raise CliError("batch: --input needs --origin (rawTFM, rawPC, <client>)")
    machine = _machine(paths)
    store = _store(paths)
    thresholds = load_thresholds(paths)
    settings = load_settings(paths, args.provider_config)
    for w in settings.warnings:
        print(f"cpeops: {w}", file=sys.stderr)
    policy = settings.policy
    jobs = JobStore.open(paths, policy)
    tracker = Tracker(store, machine, paths.history, thresholds)
    loader = build_loader(paths, settings, on_step=lambda step: print(f"cpeops: {step} …", file=sys.stderr))
    l0 = L0Runner(paths, store, tracker, jobs, loader, thresholds)
    batch_id = args.batch_id or default_batch_id(args.stage, args.origin, args.input, args.records)
    print(f"cpeops batch {batch_id}: stage {args.stage}, thresholds calibrated: "
          f"{'yes' if thresholds.calibrated else 'no'}, policy.auto_enrich = {policy.auto_enrich}",
          file=sys.stderr)

    aggregators = _aggregators(paths, settings)
    needs_provider = args.stage == "l2" or policy.auto_enrich == "l1+l2"
    l2_factory = None
    fetch_cfg = settings.fetch
    needs_l1 = args.stage == "l1" or policy.auto_enrich in ("l1", "l1+l2")
    capture = None
    if not args.no_capture and (needs_provider or needs_l1):
        # One capture per batch, on by default (§11.11.3): L1 searches, fetches
        # and L2 answers land in the same file, so --replay reproduces the run.
        capture = ReplayCapture(paths.under_data(f"data/captures/{batch_id}.json"),
                                provider=settings.search.provider or "", model="",
                                task="batch")
    if needs_provider:
        try:
            provider, task = provider_for_task(settings, "enrich-l2", provider_override=args.provider,
                                               model_override=args.model, replay_path=args.replay)
        except (ProviderError, ConfigError) as exc:
            raise CliError(f"batch: {exc}")
        for w in provider.warnings:
            print(f"cpeops: {w}", file=sys.stderr)
        fetcher = (ReplayFetcher(provider.fetch_records()) if args.replay else
                   Fetcher(FetchCache(paths.under_data(fetch_cfg.cache_dir)),
                           timeout_s=fetch_cfg.timeout_s, user_agent=fetch_cfg.user_agent))
        if capture is not None:                      # label the shared capture with the L2 task
            capture.data.update({"provider": task.provider, "model": task.model or "", "task": task.name})
        config = L2Config.from_settings(thresholds, task.retries, prompt_max_tokens=fetch_cfg.max_tokens,
                                        max_urls=fetch_cfg.max_urls)

        def l2_factory(trigger):
            try:
                return L2Runner(paths, store, tracker, jobs, provider, fetcher, config,
                                identity=trigger.get("identity") or "", thresholds=thresholds,
                                aggregators=aggregators,
                                allow_aggregator_urls=fetch_cfg.allow_non_vendor_domains,
                                capture=capture, trigger=trigger,
                                resolve_again=lambda rec: l0.resolve(rec, query_mode="entities"))
            except (FileNotFoundError, ValueError) as exc:
                raise CliError(f"batch: {exc}")

    l1_factory = _l1_factory(args, paths, store, tracker, jobs, settings, thresholds, aggregators,
                             needed=needs_l1, capture=capture)
    runner = BatchRunner(paths, store, tracker, jobs, machine, thresholds, policy, l0, l2_factory,
                         l1_factory, log=print, render_every=args.render_every)
    from .batch import BatchReport
    report = BatchReport(batch_id, args.stage)
    ids: list[str] = []
    try:
        if args.input:
            rows = load_inputs(args.input)
            ids.extend(runner.ensure_records(rows, args.origin, entities_source=args.entities_source,
                                             report=report))
        for rid in args.records or []:
            if rid not in ids:
                ids.append(rid)
        report = runner.run(ids, stage=args.stage, batch_id=batch_id, reopen=args.reopen,
                            query_mode=args.query_mode, limit=args.limit, identity=args.identity,
                            report=report)
    except BatchError as exc:
        raise CliError(f"batch: {exc}")
    sys.stderr.write(report.to_text())
    if needs_provider:
        for w in provider.warnings:
            print(f"cpeops: {w}", file=sys.stderr)
    return 0


# ---------------------------------------------------------------- export

def cmd_export(args) -> int:
    from .export import ExportError, read_queue_csv, write_bias_report, write_gold, write_nvd_xml, write_results

    paths = _paths(args)
    if args.format == "nvd-xml":
        if not args.results:
            raise CliError("export --format nvd-xml: give the output path as --results OUT_XML")
        settings = load_settings(paths, args.provider_config)
        custom_paths = settings.custom_dictionaries(paths)
        if args.origin:
            custom_paths = [p for p in custom_paths if p.stem == args.origin] or \
                           [paths.custom_dir / f"{args.origin}.jsonl"]
        schema = load_custom_schema(paths.custom_schema)
        try:
            n = write_nvd_xml(args.results, custom_paths, schema, settings=settings, repo_root=paths.root)
        except ExportError as exc:
            raise CliError(str(exc))
        print(f"exported {n} entries -> {args.results}")
        return 0
    if args.gold:
        if not args.queue:
            raise CliError("export --gold: --queue <in.csv> is required")
        store = _store(paths)
        try:
            queue_rows = read_queue_csv(args.queue)
            summary = write_gold(args.gold, args.queue, store)
        except (ExportError, RecordError) as exc:
            raise CliError(str(exc))
        sys.stdout.write(summary.to_text(args.gold))
        if args.bias:
            report = write_bias_report(args.bias, queue_rows, store, queue_name=Path(args.queue).name)
            print(f"bias report -> {args.bias} "
                  f"(blind compared {report['blind']['compared']}, "
                  f"accept-as-is {report['assisted']['accept_as_is_rate']})")
        return 0
    if not args.results:
        raise CliError("export: give --results <out.csv> or --gold <out.csv> --queue <in.csv>")
    store = _store(paths)
    try:
        n = write_results(args.results, store.iter_records(), origin=args.origin, states=args.state)
    except (ExportError, RecordError) as exc:
        raise CliError(str(exc))
    print(f"exported {n} record(s) -> {args.results}")
    return 0


# ------------------------------------------------------------------- web

def cmd_web(args) -> int:
    from .resolve import build_loader
    from .web import WebError, serve

    paths = _paths(args)
    identity = (args.identity or "").strip()
    if not identity:
        raise CliError("web: --identity is required")
    machine = _machine(paths)
    store = _store(paths)
    thresholds = load_thresholds(paths)
    tracker = Tracker(store, machine, paths.history, thresholds)
    settings = load_settings(paths, args.provider_config)
    jobs = JobStore.open(paths, settings.policy)
    # F-39 (S-12/F11.3): built here, loaded lazily on the first GET /api/pair
    # (IndexLoader.load() only reads the snapshot inside for_origin()) — a
    # verdict-only session never pays for it.
    index_loader = build_loader(paths, settings)
    try:
        serve(args.queue, identity, store, tracker, candidates=args.candidates, port=args.port,
             jobs=jobs, paths=paths, settings=settings, thresholds=thresholds,
             provider_config=args.provider_config, index_loader=index_loader)
    except WebError as exc:
        raise CliError(str(exc))
    return 0


# ------------------------------------------------------------ jobs/usage

def cmd_jobs(args) -> int:
    paths = _paths(args)
    settings = load_settings(paths, args.provider_config)
    jobs = JobStore.open(paths, settings.policy)
    since = parse_since(args.since)
    selected = []
    for job in jobs.iter_jobs():
        if args.running and job.status != "running":
            continue
        if since and job.data["updated_at"] < since:
            continue
        if args.record and job.record != args.record:
            continue
        selected.append(job)
    if not selected:
        raise CliError("jobs: no job matches")
    sys.stdout.write(render_jobs(selected))
    return 0


def cmd_usage(args) -> int:
    paths = _paths(args)
    settings = load_settings(paths, args.provider_config)
    jobs = JobStore.open(paths, settings.policy)
    try:
        report = jobs.usage(since=parse_since(args.since), by=args.by, origin=args.origin)
    except JobError as exc:
        raise CliError(str(exc))
    if report["total"]["jobs"] == 0:
        raise CliError("usage: no jobs in range")
    sys.stdout.write(render_usage(report))
    return 0


# -------------------------------------------------------------- calibrate

def cmd_calibrate(args) -> int:
    from .calibrate import calibrate, read_queue_csv, write_archive

    paths = _paths(args)
    store = _store(paths)
    thresholds = load_thresholds(paths)
    try:
        rows = read_queue_csv(args.labels)
    except Exception as exc:  # ExportError
        raise CliError(f"calibrate: {exc}")
    report = calibrate(rows, store, thresholds, origin=args.origin or "")
    print(f"calibrate: {report.n_rows} row(s) in {args.labels} — "
          f"blind samples {report.lane_counts['blind']}, assisted {report.lane_counts['assisted']}")
    for name, c in report.components.items():
        p = c.combined
        print(f"  {name}: current {c.current:.2f} -> picked {p['picked']:.2f} "
              f"(precision {p['precision']}, coverage {p['coverage']}, "
              f"target met: {p['met_target']})")
    if args.out:
        import platform
        write_archive(args.out, report, queue_path=args.labels,
                      machine=f"{platform.node() or 'unknown'} ({platform.system()})",
                      code_note="cpeops calibrate (src/cpeops/calibrate.py)")
        print(f"archived -> {args.out}")
    return 0


# ------------------------------------------------------------------ main

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cpeops", description=__doc__.split("\n\n")[0])
    parser.add_argument("--version", action="version", version=f"cpeops {__version__}")
    parser.add_argument("--root", help="repository root (default: auto-detect)")
    parser.add_argument("--data", help="data root for records/history/dictionaries (default: root)")
    parser.add_argument("--no-dotenv", action="store_true", help="do not load <root>/.env into the environment")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("tracker", help="records, transitions and the rendered tracker")
    p.add_argument("--render", action="store_true", help="regenerate data/tracker.md")
    p.add_argument("--out", help="tracker output path (with --render)")
    p.add_argument("--print", action="store_true", help="also print the rendered tracker")
    p.add_argument("--add", metavar="INPUT", help="create a PENDING record for INPUT")
    p.add_argument("--origin", help="origin of the input (rawTFM, rawPC, <client>)")
    p.add_argument("--kind", default="title", choices=["title", "vendor_product_version", "cve"])
    p.add_argument("--set-state", metavar="INPUT_ID", help="transition one record")
    p.add_argument("--to", help="target state (with --set-state)")
    p.add_argument("--actor", default="human", choices=["human", "pipeline", "ingest", "integrity"])
    p.add_argument("--identity", help="who acts (required for human transitions)")
    p.add_argument("--reason", help="closed-vocabulary reason (templates/states.yml)")
    p.add_argument("--reopen", action="store_true", help="pipeline reopen flag")
    p.set_defaults(func=cmd_tracker)

    p = sub.add_parser("ingest", help="custom dictionary writes (only from VALIDATED)")
    p.add_argument("--migrate-nie", action="store_true", help="one-shot NIE CSV -> JSONL")
    p.add_argument("--csv", help="NIE csv (default data/dictionaries/motherhacker.csv)")
    p.add_argument("input_ids", nargs="*", metavar="INPUT_ID", help="VALIDATED records to publish")
    p.add_argument("--all-validated", action="store_true", help="every VALIDATED record")
    p.add_argument("--out", help="target jsonl (default dictionaries/custom/<origin>.jsonl, or the NIE migration target)")
    p.add_argument("--origin", help="target custom dictionary / forced origin of migrated rows (default motherhacker)")
    p.add_argument("--force", action="store_true", help="overwrite an existing target (--migrate-nie only)")
    p.add_argument("--dry-run", action="store_true", help="print the entries that would be written; touch nothing")
    p.add_argument("--official", action="store_true", help="also check the official snapshot for duplicates")
    p.add_argument("--provider-config", help="providers.yml to read ingest.public_origins from")
    p.set_defaults(func=cmd_ingest)

    p = sub.add_parser("audit", help="offline checks over records, history and dictionaries")
    p.add_argument("--integrity", action="store_true", help="run the integrity checks (section 6.9)")
    p.add_argument("--official", action="store_true", help="also load the official snapshot")
    p.add_argument("--config", help="providers.yml to read index.* from")
    p.add_argument("--out", help="write the markdown report here as well")
    p.set_defaults(func=cmd_audit)

    p = sub.add_parser("search", help="import search hits recorded by the interactive "
                                      "session's own tools (session 4c)")
    p.add_argument("--import", dest="import_", metavar="HITS_JSON",
                   help="JSON list of {title, url, snippet, rank?} the session's own "
                        "tools returned")
    p.add_argument("--input-id", help="existing record the hits belong to (required)")
    p.add_argument("--identity", help="who searched (stamped as provider: session:<identity>)")
    p.add_argument("--engine", help="provenance only: WebSearch, chrome-extension, playwright…")
    p.add_argument("--capture", help="also append to this replay capture's search section")
    p.add_argument("--provider-config", help="providers.yml to read search.cache_dir/ttl_days from")
    p.set_defaults(func=cmd_search)

    p = sub.add_parser("enrich", help="L1 search or L2 model call, inside a job")
    p.add_argument("--l1", action="store_true",
                   help="run the L1 search stage (writes vendor/product hints and URLs, no model call)")
    p.add_argument("--l2", action="store_true", help="run the L2 stage: one missing component per model call")
    p.add_argument("input_id", nargs="?", help="record to enrich")
    p.add_argument("--all-pending", action="store_true", help="every PENDING/UNRESOLVED record")
    p.add_argument("--identity", help="who triggers the jobs (required)")
    p.add_argument("--urls", nargs="*", help="pages to fetch as context (--l2 only; --l1 has none)")
    p.add_argument("--provider-config", help="providers.yml (default config/providers.yml or the example)")
    p.add_argument("--provider", help="override tasks.enrich-l2.provider (name in providers.yml)")
    p.add_argument("--model", help="override tasks.enrich-l2.model")
    p.add_argument("--replay", help="replay capture (answers + fetch) instead of a live provider")
    p.add_argument("--capture", help="write a replay capture of this run here")
    p.add_argument("--no-resolve", action="store_true", help="skip the resolve-again tail (L0 over the enriched triple)")
    p.set_defaults(func=cmd_enrich)

    p = sub.add_parser("resolve", help="L0 over records: dictionaries only, zero tokens, one job per pass")
    p.add_argument("input_id", nargs="?", help="record to resolve")
    p.add_argument("--all-pending", action="store_true", help="every PENDING record (+ UNRESOLVED/RESOLVED with --reopen)")
    p.add_argument("--identity", help="who triggers the jobs (required)")
    p.add_argument("--query-mode", default="auto", choices=["auto", "title", "entities", "both"],
                   help="auto = entities when the record has vendor/product values, else title")
    p.add_argument("--reopen", action="store_true", help="reopen UNRESOLVED/RESOLVED records first")
    p.add_argument("--provider-config", help="providers.yml to read index.* from")
    p.set_defaults(func=cmd_resolve)

    p = sub.add_parser("generate", help="propose a CPE (case A/B/C) and score it, inside a job (contract F10.6)")
    p.add_argument("input_id", nargs="?", help="record to generate for")
    p.add_argument("--all-pending", action="store_true", help="every PENDING record")
    p.add_argument("--identity", help="who triggers the job (required)")
    p.add_argument("--provider-config", help="providers.yml (default config/providers.yml or the example)")
    p.add_argument("--replay", help="replay capture instead of a live provider (case B/C)")
    p.set_defaults(func=cmd_generate)

    p = sub.add_parser("batch", help="resumable pipeline run over many records (one job per record and stage)")
    p.add_argument("--input", help="csv (title/input header, or header-less gold) or jsonl of inputs")
    p.add_argument("--origin", help="origin for records created from --input")
    p.add_argument("--records", nargs="*", metavar="INPUT_ID", help="existing records to process")
    p.add_argument("--stage", default="l0", choices=["l0", "l1", "l2"],
                   help="entry point of the chain: l0 (default), l1 (search) or l2 (+ resolve-again); "
                        "policy.auto_enrich decides how far the chain runs")
    p.add_argument("--limit", type=int, help="process at most N records")
    p.add_argument("--reopen", action="store_true", help="reopen terminal/UNRESOLVED records (dictionary refresh)")
    p.add_argument("--identity", help="who launched the batch (recorded in trigger.identity)")
    p.add_argument("--batch-id", help="resume/continue this batch id (default: deterministic from the selection)")
    p.add_argument("--query-mode", default="auto", choices=["auto", "title", "entities", "both"])
    p.add_argument("--entities-source", help="source of vendor/product/version columns in --input "
                                             "(agent-L2:<provider>/<model> | human:<identity>); required when present")
    p.add_argument("--no-capture", action="store_true", help="do not write data/captures/<batch_id>.json")
    p.add_argument("--render-every", type=int, default=50, help="render the tracker every N records (0 = end only)")
    p.add_argument("--provider-config", help="providers.yml (default config/providers.yml or the example)")
    p.add_argument("--provider", help="override tasks.enrich-l2.provider")
    p.add_argument("--model", help="override tasks.enrich-l2.model")
    p.add_argument("--replay", help="replay capture instead of a live provider (stage l2)")
    p.set_defaults(func=cmd_batch)

    p = sub.add_parser("export", help="views generated from records")
    p.add_argument("--results", metavar="OUT_CSV_OR_XML", help="write the old results.csv view, or (with --format nvd-xml) the XML dictionary")
    p.add_argument("--format", choices=["nvd-xml"], help="nvd-xml: write official-cpe-dictionary_v2.3-shaped XML from the custom dictionaries")
    p.add_argument("--provider-config", help="providers.yml to read index.custom / ingest.public_origins from (--format nvd-xml)")
    p.add_argument("--origin", help="only records of this origin (--results); with --format nvd-xml, a single origin's file")
    p.add_argument("--state", nargs="*", help="only records in these states")
    p.add_argument("--gold", metavar="OUT_CSV", help="merge --queue with the stamped records into a gold CSV (F10.5)")
    p.add_argument("--queue", metavar="IN_CSV", help="gold queue CSV (review portal output) to merge with --gold")
    p.add_argument("--bias", metavar="OUT_JSON", help="also write the bias report (aggregates only, with --gold)")
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("web", help="verdict server (F10.5/F10.6) + Today operating view (F10.7, /today)")
    p.add_argument("--queue", help="gold queue CSV (rows without a final verdict) — component verdicts")
    p.add_argument("--candidates", action="store_true",
                   help="also serve records in CANDIDATE for validate/reject (F10.6 §10); "
                        "may be combined with --queue")
    p.add_argument("--identity", required=True, help="who verdicts / launches jobs (required at startup)")
    p.add_argument("--port", type=int, default=8766)
    p.add_argument("--provider-config", help="providers.yml to read policy/index/tasks from (Today + Config, F10.7)")
    p.set_defaults(func=cmd_web)

    p = sub.add_parser("jobs", help="list jobs (the ledger)")
    p.add_argument("--running", action="store_true", help="only running jobs")
    p.add_argument("--since", help="24h, 7d, 30m or an ISO timestamp")
    p.add_argument("--record", help="only jobs of this record")
    p.add_argument("--provider-config", help="providers.yml to read policy.jobs_dir from")
    p.set_defaults(func=cmd_jobs)

    p = sub.add_parser("usage", help="tokens and calls summed over jobs")
    p.add_argument("--since", help="24h, 7d, 30m or an ISO timestamp")
    p.add_argument("--by", choices=["provider", "task", "origin"], help="group key")
    p.add_argument("--origin", help="only jobs of this origin")
    p.add_argument("--provider-config", help="providers.yml to read policy.jobs_dir from")
    p.set_defaults(func=cmd_usage)

    p = sub.add_parser("calibrate", help="sweep per-component thresholds against a labelled gold "
                                         "queue (ARCHITECTURE.md §10.2)")
    p.add_argument("--labels", required=True, metavar="QUEUE_CSV",
                   help="closed gold queue (cpegen review / cpeops web format) — the labelled sample; "
                        "stays outside git for client origins (I-13)")
    p.add_argument("--origin", help="label only, recorded in the report (measurement runs over "
                                    "whatever records --labels' titles resolve to)")
    p.add_argument("--out", metavar="ARCHIVE_DIR",
                   help="write PROVENANCE.md + metrics.json here (aggregates only, I-13); "
                        "typically under data/benchmarks/<date>-calibration-<origin>-<machine>/")
    p.set_defaults(func=cmd_calibrate)

    # D-8 (2026-09-01): a single CLI namespace. Every cpegen subcommand
    # registers on this same parser; the `cpegen` console script is an
    # alias of this main (post-merge step 4 of F10.8).
    from cpegen import cli as cpegen_cli
    cpegen_cli.register_subcommands(sub)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.no_dotenv:
        try:
            loaded = load_dotenv(Paths.at(args.root, args.data).root / ".env")
        except ConfigError:
            loaded = []
        if loaded:
            print(f"cpeops: loaded {len(loaded)} variable(s) from .env: {', '.join(loaded)}", file=sys.stderr)
    try:
        return args.func(args)
    except ConfigError as exc:
        raise CliError(str(exc))


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
