"""Paths and configuration for cpe-ops.

Two roots (ARCHITECTURE.md §2.3):

- ``root``: the repository — where ``templates/states.yml``,
  ``lib/schemas/*.json`` and ``config/*.yml`` live. Found by walking up
  from the working directory to the first directory holding
  ``templates/states.yml`` (falls back to the source checkout this
  package was imported from).
- ``data_root``: where records, history, tracker and custom dictionaries
  live. Defaults to ``root``; tests and fixtures point it elsewhere.

Secrets never live in config: ``providers.yml`` names environment
variables, and this module never reads them.
"""

from __future__ import annotations

import copy
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import yamlish

ACTIVE_COMPONENTS = ("part", "vendor", "product", "version")
ALL_COMPONENTS = ("part", "vendor", "product", "version", "update", "edition",
                  "language", "sw_edition", "target_sw", "target_hw", "other")


class ConfigError(ValueError):
    """A configuration file is missing, malformed or incomplete."""


def find_root(start: Path | str | None = None) -> Path:
    """Walk up from ``start`` (default: cwd) to the repository root."""
    here = Path(start or os.getcwd()).resolve()
    for candidate in (here, *here.parents):
        if (candidate / "templates" / "states.yml").is_file():
            return candidate
    pkg_root = Path(__file__).resolve().parents[2]
    if (pkg_root / "templates" / "states.yml").is_file():
        return pkg_root
    raise ConfigError("cannot find the repository root (templates/states.yml); "
                      "pass --root")


@dataclass(frozen=True)
class Paths:
    root: Path
    data_root: Path

    @classmethod
    def at(cls, root: Path | str | None = None,
           data_root: Path | str | None = None) -> "Paths":
        r = Path(root).resolve() if root else find_root()
        d = Path(data_root).resolve() if data_root else r
        return cls(root=r, data_root=d)

    # repository side (design files)
    @property
    def states_yml(self) -> Path:
        return self.root / "templates" / "states.yml"

    @property
    def record_schema(self) -> Path:
        return self.root / "lib" / "schemas" / "component.schema.json"

    @property
    def custom_schema(self) -> Path:
        return self.root / "lib" / "schemas" / "custom_dictionary.schema.json"

    @property
    def thresholds_yml(self) -> Path:
        return self.root / "config" / "thresholds.yml"

    @property
    def thresholds_local_yml(self) -> Path:
        return self.root / "config" / "thresholds.local.yml"

    @property
    def providers_yml(self) -> Path:
        return self.root / "config" / "providers.yml"

    @property
    def providers_example_yml(self) -> Path:
        return self.root / "config" / "providers.example.yml"

    # data side (records, history, dictionaries)
    @property
    def records_dir(self) -> Path:
        return self.data_root / "data" / "records"

    @property
    def history(self) -> Path:
        return self.data_root / "data" / "history.jsonl"

    @property
    def tracker_md(self) -> Path:
        return self.data_root / "data" / "tracker.md"

    @property
    def aliases_yml(self) -> Path:
        return self.data_root / "data" / "aliases.yml"

    @property
    def custom_dir(self) -> Path:
        return self.data_root / "dictionaries" / "custom"

    @property
    def nie_csv(self) -> Path:
        return self.data_root / "data" / "dictionaries" / "motherhacker.csv"

    @property
    def job_schema(self) -> Path:
        return self.root / "lib" / "schemas" / "job.schema.json"

    @property
    def shared_rules_md(self) -> Path:
        return self.root / "modes" / "_shared.md"

    @property
    def enrich_prompt_md(self) -> Path:
        return self.root / "batch" / "enrich-prompt.md"

    def under_data(self, relative: str | Path) -> Path:
        """Resolve a config path against ``data_root`` unless absolute."""
        p = Path(str(relative))
        return p if p.is_absolute() else self.data_root / p

    def under_root(self, relative: str | Path) -> Path:
        """Resolve a config path against ``root`` unless absolute — for
        design files that live in the repository, not in the data root
        (``config/aggregators.txt``, §4.3)."""
        p = Path(str(relative))
        return p if p.is_absolute() else self.root / p


# ------------------------------------------------------------ thresholds

@dataclass
class Thresholds:
    """``config/thresholds.yml`` as an object with the checks cpe-ops needs."""

    raw: dict[str, Any]

    @property
    def calibrated(self) -> bool:
        return bool(self.raw.get("calibrated", False))

    def resolve(self, component: str) -> float:
        return float(self.raw["components"][component]["resolve"])

    def candidate_min(self, component: str) -> float:
        return float(self.raw["components"][component]["candidate_min"])

    def section(self, name: str) -> dict[str, Any]:
        return dict(self.raw.get(name) or {})


def _deep_merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def load_thresholds(paths: Paths) -> Thresholds:
    path = paths.thresholds_yml
    if not path.is_file():
        raise ConfigError(f"missing {path}")
    raw = yamlish.load(path)
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: expected a mapping at top level")
    if paths.thresholds_local_yml.is_file():
        local = yamlish.load(paths.thresholds_local_yml)
        if isinstance(local, dict):
            raw = _deep_merge(raw, local)
    comps = raw.get("components")
    if not isinstance(comps, dict):
        raise ConfigError(f"{path}: 'components' mapping is required")
    for name in ACTIVE_COMPONENTS:
        entry = comps.get(name)
        if not isinstance(entry, dict):
            raise ConfigError(f"{path}: components.{name} is required")
        for key in ("resolve", "candidate_min"):
            value = entry.get(key)
            if not isinstance(value, (int, float)) or isinstance(value, bool) or not 0 <= value <= 1:
                raise ConfigError(f"{path}: components.{name}.{key} must be a number in [0, 1]")
    return Thresholds(raw)


# ------------------------------------------------------------- providers

STRUCTURED_OUTPUT_MODES = ("json_schema", "json_object", "none")
PROVIDER_TYPES = ("openai-compatible", "lmstudio", "anthropic", "mock", "replay")
AUTO_ENRICH_MODES = ("none", "l1", "l1+l2")


def _int(value: Any, name: str, default: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise ConfigError(f"{name} must be a non-negative number, got {value!r}")
    return int(value)


DEFAULT_TRANSPORT_FAILURES = 6


@dataclass(frozen=True)
class Budget:
    """``policy.budget`` (ARCHITECTURE.md §4.9). ``None`` = unlimited."""

    tokens_per_run: int | None = None
    tokens_per_record: int | None = None
    l2_calls_per_record: int | None = None
    # Decision 2026-08-24 (session 3, ARCHITECTURE.md 11.12): token-free
    # transport failures (dead endpoint, 401, timeout) are bounded by their
    # own counter instead of burning ``l2_calls_per_record``. Scope
    # narrowed 2026-09-09 (D-26/F-25): the count is **per job** (per
    # launch) — a fresh job always starts at zero, so an infrastructure
    # outage cannot lock a record forever; no reset needed. None = unlimited.
    transport_failures_per_record: int | None = DEFAULT_TRANSPORT_FAILURES


@dataclass(frozen=True)
class Policy:
    """``policy`` section of ``providers.yml`` with the documented defaults."""

    auto_enrich: str = "none"
    budget: Budget = Budget()
    estimate_l2_tokens_per_call: int = 1200
    estimate_l1_tokens_per_call: int = 0
    job_timeout_s: int = 900
    jobs_dir: str = "data/jobs"
    # F-26/D-25 (S-10b contract §2): how many `cpeops batch` subprocesses the
    # portal's Launcher runs at once; a session's own CLI use is unaffected.
    launch_max_concurrent: int = 1

    @classmethod
    def from_raw(cls, raw: dict[str, Any] | None) -> "Policy":
        raw = dict(raw or {})
        auto = str(raw.get("auto_enrich", "none"))
        if auto not in AUTO_ENRICH_MODES:
            raise ConfigError(f"policy.auto_enrich must be one of {AUTO_ENRICH_MODES}, got {auto!r}")
        b = raw.get("budget") or {}
        if not isinstance(b, dict):
            raise ConfigError("policy.budget must be a mapping")
        est = raw.get("estimate") or {}
        if not isinstance(est, dict):
            raise ConfigError("policy.estimate must be a mapping")
        launch = raw.get("launch") or {}
        if not isinstance(launch, dict):
            raise ConfigError("policy.launch must be a mapping")
        launch_max_concurrent = 1
        if launch.get("max_concurrent") is not None:
            launch_max_concurrent = _int(launch.get("max_concurrent"), "policy.launch.max_concurrent", 1)
            if launch_max_concurrent < 1:
                raise ConfigError(f"policy.launch.max_concurrent must be >= 1, got {launch.get('max_concurrent')!r}")
        budget = Budget(
            tokens_per_run=None if b.get("tokens_per_run") is None else _int(b.get("tokens_per_run"), "policy.budget.tokens_per_run", 0),
            tokens_per_record=None if b.get("tokens_per_record") is None else _int(b.get("tokens_per_record"), "policy.budget.tokens_per_record", 0),
            l2_calls_per_record=None if b.get("l2_calls_per_record") is None else _int(b.get("l2_calls_per_record"), "policy.budget.l2_calls_per_record", 0),
            transport_failures_per_record=(DEFAULT_TRANSPORT_FAILURES if "transport_failures_per_record" not in b
                                           else None if b.get("transport_failures_per_record") is None
                                           else _int(b.get("transport_failures_per_record"), "policy.budget.transport_failures_per_record", 0)),
        )
        return cls(
            auto_enrich=auto,
            budget=budget,
            estimate_l2_tokens_per_call=_int(est.get("l2_tokens_per_call"), "policy.estimate.l2_tokens_per_call", 1200),
            estimate_l1_tokens_per_call=_int(est.get("l1_tokens_per_call"), "policy.estimate.l1_tokens_per_call", 0),
            job_timeout_s=_int(raw.get("job_timeout_s"), "policy.job_timeout_s", 900),
            jobs_dir=str(raw.get("jobs_dir") or "data/jobs"),
            launch_max_concurrent=launch_max_concurrent,
        )


@dataclass(frozen=True)
class TaskConfig:
    """One entry of ``tasks``: which provider/model answers a pipeline task."""

    name: str
    provider: str
    model: str | None
    retries: int


@dataclass(frozen=True)
class ProviderConfig:
    """One entry of ``providers``: how to talk to an endpoint. Secrets are
    never here — ``api_key_env`` / ``path_env`` name environment variables."""

    name: str
    type: str
    base_url: str | None = None
    api_key_env: str | None = None
    path_env: str | None = None
    structured_output: str = "none"
    timeout_s: float | None = None
    max_tokens: int = 512
    temperature: float = 0.0
    reasoning: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


SEARCH_PROVIDERS = ("brave", "serpapi", "session", "none", "scripted", "replay")


@dataclass(frozen=True)
class SearchConfig:
    """``search`` section of ``providers.yml`` (ARCHITECTURE.md §4.3).

    Modelled on :class:`FetchConfig` (session 4a): a frozen value object
    read by the L1 runner and by ``audit --integrity``. The key itself is
    never here — only the name of the environment variable that holds it.
    ``provider: none`` means L1 is not wired: the runner refuses to run
    rather than search with an unknown backend. ``provider: session``
    (session 4c, 2026-08-25) means L1 never calls out itself: the
    interactive session searches with its own tools and imports the hits
    through ``cpeops search --import``; L1 then runs from the on-disk
    cache only — a record with no cached search is ``status:
    unavailable``, never a live call."""

    provider: str = "none"
    api_key_env: str | None = None
    cache_dir: str = "data/cache/search"
    ttl_days: int = 30
    max_results: int = 10
    aggregators_file: str = "config/aggregators.txt"

    @property
    def enabled(self) -> bool:
        return self.provider != "none"


@dataclass(frozen=True)
class FetchConfig:
    cache_dir: str = "data/cache/fetch"
    max_urls: int = 3
    max_tokens: int = 3000
    timeout_s: float = 20.0
    user_agent: str = "cpe-ops/0.1"
    allow_non_vendor_domains: bool = True


@dataclass
class Settings:
    """``config/providers.yml`` (or the example file when absent)."""

    raw: dict[str, Any]
    source: Path
    is_example: bool = False
    warnings: list[str] = field(default_factory=list)

    def section(self, name: str) -> dict[str, Any]:
        value = self.raw.get(name)
        return dict(value) if isinstance(value, dict) else {}

    @property
    def policy(self) -> Policy:
        return Policy.from_raw(self.section("policy"))

    @property
    def search(self) -> SearchConfig:
        raw = self.section("search")
        provider = str(raw.get("provider") or "none")
        if provider not in SEARCH_PROVIDERS:
            raise ConfigError(f"{self.source}: search.provider must be one of {SEARCH_PROVIDERS}, "
                              f"got {provider!r}")
        return SearchConfig(
            provider=provider,
            api_key_env=None if raw.get("api_key_env") is None else str(raw["api_key_env"]),
            cache_dir=str(raw.get("cache_dir") or "data/cache/search"),
            ttl_days=_int(raw.get("ttl_days"), "search.ttl_days", 30),
            max_results=_int(raw.get("max_results"), "search.max_results", 10),
            aggregators_file=str(raw.get("aggregators_file") or "config/aggregators.txt"),
        )

    @property
    def fetch(self) -> FetchConfig:
        raw = self.section("fetch")
        return FetchConfig(
            cache_dir=str(raw.get("cache_dir") or "data/cache/fetch"),
            max_urls=_int(raw.get("max_urls"), "fetch.max_urls", 3),
            max_tokens=_int(raw.get("max_tokens"), "fetch.max_tokens", 3000),
            timeout_s=float(raw.get("timeout_s") or 20),
            user_agent=str(raw.get("user_agent") or "cpe-ops/0.1"),
            allow_non_vendor_domains=bool(raw.get("allow_non_vendor_domains", True)),
        )

    def task(self, name: str) -> TaskConfig:
        tasks = self.section("tasks")
        raw = tasks.get(name)
        if not isinstance(raw, dict):
            raise ConfigError(f"{self.source}: tasks.{name} is not configured")
        provider = raw.get("provider")
        if not provider or not isinstance(provider, str):
            raise ConfigError(f"{self.source}: tasks.{name}.provider is required")
        model = raw.get("model")
        return TaskConfig(name=name, provider=provider,
                          model=None if model is None else str(model),
                          retries=_int(raw.get("retries"), f"tasks.{name}.retries", 0))

    def provider(self, name: str) -> ProviderConfig:
        providers = self.section("providers")
        raw = providers.get(name)
        if not isinstance(raw, dict):
            raise ConfigError(f"{self.source}: providers.{name} is not configured")
        ptype = str(raw.get("type") or "")
        if ptype not in PROVIDER_TYPES:
            raise ConfigError(f"{self.source}: providers.{name}.type must be one of {PROVIDER_TYPES}, got {ptype!r}")
        so = str(raw.get("structured_output") or "none")
        if so not in STRUCTURED_OUTPUT_MODES:
            raise ConfigError(f"{self.source}: providers.{name}.structured_output must be one of {STRUCTURED_OUTPUT_MODES}, got {so!r}")
        extra = raw.get("extra") or {}
        if not isinstance(extra, dict):
            raise ConfigError(f"{self.source}: providers.{name}.extra must be a mapping")
        reasoning = raw.get("reasoning")
        if isinstance(reasoning, bool):       # unquoted on/off is a YAML 1.1 boolean
            reasoning = "on" if reasoning else "off"
        return ProviderConfig(
            name=name, type=ptype,
            base_url=None if raw.get("base_url") is None else str(raw["base_url"]),
            api_key_env=None if raw.get("api_key_env") is None else str(raw["api_key_env"]),
            path_env=None if raw.get("path_env") is None else str(raw["path_env"]),
            structured_output=so,
            timeout_s=None if raw.get("timeout_s") is None else float(raw["timeout_s"]),
            max_tokens=_int(raw.get("max_tokens"), f"providers.{name}.max_tokens", 512),
            temperature=float(raw.get("temperature") or 0.0),
            reasoning=None if reasoning is None else str(reasoning),
            extra=dict(extra),
        )

    def custom_dictionaries(self, paths: Paths) -> list[Path]:
        """Custom dictionary files from ``index.custom``, resolved against
        ``data_root`` when relative. Missing files are *not* filtered here:
        the caller decides whether absence is an error."""
        index = self.section("index")
        entries = index.get("custom") or []
        out = []
        for entry in entries:
            p = Path(str(entry))
            out.append(p if p.is_absolute() else paths.data_root / p)
        return out

    def official_snapshot(self, paths: Paths) -> Path | None:
        index = self.section("index")
        value = index.get("official_snapshot")
        if not value:
            return None
        p = Path(str(value))
        return p if p.is_absolute() else paths.data_root / p


def load_settings(paths: Paths, path: Path | str | None = None) -> Settings:
    chosen = Path(path) if path else paths.providers_yml
    is_example = False
    if not chosen.is_file():
        if path:
            raise ConfigError(f"missing {chosen}")
        chosen = paths.providers_example_yml
        is_example = True
        if not chosen.is_file():
            raise ConfigError(f"missing {paths.providers_yml} and {chosen}")
    raw = yamlish.load(chosen)
    if not isinstance(raw, dict):
        raise ConfigError(f"{chosen}: expected a mapping at top level")
    settings = Settings(raw=raw, source=chosen, is_example=is_example)
    if is_example:
        settings.warnings.append(
            f"config/providers.yml not found; using {chosen.name} (no secrets, example model ids)")
    return settings


# ------------------------------------------------- api_key_env hygiene
#
# ``api_key_env`` must hold the *name* of an environment variable. A key
# pasted there instead (seen live 2026-12-12) is never read as a key, and
# every place that prints the "name" would print the secret. Anything that
# is not an UPPER_SNAKE name of sane length is treated as a secret: never
# shown, never logged.

_ENV_NAME_RE = re.compile(r"^[A-Z_][A-Z0-9_]{0,63}$")
ENV_NAME_PLACEHOLDER = "<api_key_env is not a variable name>"


def is_env_name(value: Any) -> bool:
    return isinstance(value, str) and bool(_ENV_NAME_RE.match(value))


def env_name_for_display(value: Any) -> str:
    """``value`` when it is a variable name, a fixed placeholder otherwise."""
    return value if is_env_name(value) else ENV_NAME_PLACEHOLDER


# ---------------------------------------------------------------- .env

_DOTENV_LINE = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")


def parse_dotenv(text: str) -> dict[str, str]:
    """``KEY=VALUE`` lines of a ``.env`` file → mapping. Comments (``#``)
    and blank lines are skipped; ``export KEY=…`` is accepted; single or
    double quotes around the value are stripped (no escape processing, no
    interpolation). Anything else is ignored, never an error — a ``.env``
    is the human's file, not ours."""
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = _DOTENV_LINE.match(line)
        if not m:
            continue
        key, value = m.group(1), m.group(2).strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        out[key] = value
    return out


def load_dotenv(path: Path | str, environ: "dict[str, str] | None" = None) -> list[str]:
    """Load ``<root>/.env`` into the environment **without overriding**
    variables already set (decision 2026-08-24, session 3, taken by
    Humbert: the file exists on the working machine and the PowerShell
    snippet was one more thing to remember). Returns the names loaded —
    never the values, which must not reach logs. A missing or unreadable
    file loads nothing."""
    env = os.environ if environ is None else environ
    path = Path(path)
    if not path.is_file():
        return []
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    loaded: list[str] = []
    for key, value in parse_dotenv(text).items():
        if key in env:
            continue
        env[key] = value
        loaded.append(key)
    return loaded
