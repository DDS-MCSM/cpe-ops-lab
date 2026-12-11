"""Provider layer (ARCHITECTURE.md §5): one call, one JSON object, inside a job.

The adapter wraps the existing ``cpegen.extractor`` providers (frozen; we
use only their duck-typed ``chat(system, user, max_tokens)`` /
``last_usage`` / ``name``) and adds what cpe-ops needs:

- :meth:`Provider.complete_json` — sends ``response_format`` where the
  endpoint supports it (``structured_output`` in ``providers.yml``),
  parses the reply and **always** validates it with
  :func:`cpeops.schema.validate`, whatever the endpoint claims.
- ``source`` = ``"<provider>/<model>"`` for the caller to stamp as
  ``agent-L2:<source>``.
- Transport errors raise :class:`ProviderError`; the caller retries per
  task config. A 400 on unsupported parameters is handled once per
  instance by the wrapped provider (existing behaviour, kept). A transport
  failure is recorded as ``usage.transport_failures`` (not ``calls``) so a
  dead endpoint is bounded by its own budget and never burns the
  record's L2 calls (session 3, §11.12).
- **Every call happens inside a job**: ``complete_json`` records
  ``step("asking <provider>/<model>")`` before and ``add_usage(...)``
  after. A call without a job is a programming error (assert).
- Secrets only via the environment variable named in the config.

Offline providers: :class:`MockProvider` (deterministic heuristic over the
prompt's data block), :class:`ScriptedProvider` (a list of canned replies,
for tests) and :class:`ReplayProvider` (answers keyed by ``(input_id,
component)`` from a capture file written by :class:`ReplayCapture`).

The two gaps of wrapping the frozen ``chat()`` (decision 2026-08-22,
session 2) were closed by D-13 in the F10.8 post-merge clean-up
(2026-09-01), as attributes on the provider with the signature intact:
``lmstudio`` (native REST) carries ``response_format`` in its payload
(same 400 fallback as its other extras) and ``anthropic`` carries a
``temperature`` attribute. The replay stays stable: the prompt text —
and so ``prompt_sha1`` — is untouched.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests

from cpegen.providers import (AnthropicProvider, LMStudioProvider, OpenAICompatProvider,
                              request_timeout)

from . import schema as cs
from .config import ConfigError, ProviderConfig, Settings, TaskConfig, env_name_for_display
from .jobs import Job
from .records import atomic_write_text, utc_now

_GRAMMAR_KEYS = {"type", "properties", "required", "enum", "const", "items",
                 "additionalProperties", "$defs", "$ref", "description", "title"}


class ProviderError(RuntimeError):
    """Transport-level failure (HTTP error, timeout, bad endpoint, replay miss)."""


@dataclass
class ProviderReply:
    """One answer. ``json`` is ``None`` when the text is not a JSON object
    or does not validate; ``error`` then says why (the caller retries)."""

    text: str
    json: dict[str, Any] | None
    usage: dict[str, int]
    model: str
    provider: str
    latency_ms: int
    error: str | None = None
    prompt_sha1: str | None = None

    @property
    def ok(self) -> bool:
        return self.json is not None and self.error is None

    @property
    def source(self) -> str:
        return f"{self.provider}/{self.model}"


def prompt_sha1(system: str, user: str) -> str:
    """Hash of the exact prompt sent (system + user), stamped in records and
    in replay captures so a replay can prove it saw the same text."""
    h = hashlib.sha1()
    h.update(system.encode("utf-8"))
    h.update(b"\n\x00\n")
    h.update(user.encode("utf-8"))
    return h.hexdigest()


def extract_json_object(text: str) -> dict[str, Any] | None:
    """The first JSON object in ``text`` (tolerates ``` fences and prose
    around it). ``None`` when there is none."""
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    while start != -1:
        depth = 0
        in_str = False
        esc = False
        for i in range(start, len(text)):
            ch = text[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        obj = json.loads(text[start:i + 1])
                        if isinstance(obj, dict):
                            return obj
                    except json.JSONDecodeError:
                        pass
                    break
        start = text.find("{", start + 1)
    return None


def grammar_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """What goes into ``response_format``: the structural subset
    (types, properties, required, enum, items, $defs/$ref) — conditionals
    and patterns are dropped, because grammar-based decoders reject or
    ignore them. Code still validates the answer with the full schema."""
    def strip(node: Any) -> Any:
        if not isinstance(node, dict):
            return node
        out: dict[str, Any] = {}
        for k, v in node.items():
            if k not in _GRAMMAR_KEYS:
                continue
            if k in ("properties", "$defs") and isinstance(v, dict):
                out[k] = {name: strip(sub) for name, sub in v.items()}   # names, not keywords
            else:
                out[k] = strip(v)
        return out
    out = strip(schema)
    if "type" not in out and "properties" in out:
        out["type"] = "object"
    return out


def estimate_tokens(text: str) -> int:
    """Cheap, provider-independent estimate (≈ 4 chars per token)."""
    return max(1, len(text) // 4) if text else 0


# ----------------------------------------------------------------- base

class Provider:
    """Contract of ARCHITECTURE.md §5. Subclasses implement :meth:`_call`."""

    name: str = "base"
    model: str = ""
    structured_output: str = "none"
    max_tokens: int = 512
    temperature: float = 0.0

    def __init__(self) -> None:
        self.warnings: list[str] = []

    @property
    def source(self) -> str:
        return f"{self.name}/{self.model}"

    def _call(self, system: str, user: str, schema: dict[str, Any], *,
              max_tokens: int, temperature: float,
              key: tuple[str, str] | None) -> tuple[str, dict[str, int]]:
        """Return ``(text, usage)``; raise :class:`ProviderError` on transport failure."""
        raise NotImplementedError

    def complete_json(self, system: str, user: str, schema: dict[str, Any], *,
                      job: Job, max_tokens: int | None = None,
                      temperature: float | None = None,
                      key: tuple[str, str] | None = None) -> ProviderReply:
        assert job is not None, "provider call outside a job is a programming error"
        assert job.status == "running", f"job {job.id} is {job.status}, not running"
        job.step(f"asking {self.source}")
        started = time.monotonic()
        try:
            text, usage = self._call(
                system, user, schema,
                max_tokens=max_tokens if max_tokens is not None else self.max_tokens,
                temperature=temperature if temperature is not None else self.temperature,
                key=key)
        except ProviderError:
            # Transport failure: nothing reached the model. Counted apart from
            # ``calls`` and bounded by transport_failures_per_record (session
            # 3 decision, ARCHITECTURE.md §11.12), never charged as an L2 call.
            latency = int((time.monotonic() - started) * 1000)
            job.add_usage(calls=0, transport_failures=1, provider=self.name, model=self.model,
                          latency_ms=latency)
            raise
        latency = int((time.monotonic() - started) * 1000)
        usage = {"in": int(usage.get("in") or 0), "out": int(usage.get("out") or 0),
                 "reasoning": int(usage.get("reasoning") or 0)}
        job.add_usage(calls=1, in_=usage["in"], out=usage["out"], reasoning=usage["reasoning"],
                      provider=self.name, model=self.model, latency_ms=latency)
        reply = ProviderReply(text=text, json=None, usage=usage, model=self.model,
                              provider=self.name, latency_ms=latency,
                              prompt_sha1=prompt_sha1(system, user))
        obj = extract_json_object(text or "")
        if obj is None:
            reply.error = "json: reply is not a JSON object"
            return reply
        errors = cs.validate(obj, schema)
        if errors:
            reply.error = "schema: " + "; ".join(str(e) for e in errors[:3])
            return reply
        reply.json = obj
        return reply


# -------------------------------------------------------------- adapter

class ChatAdapter(Provider):
    """Wraps a ``cpegen.extractor`` provider instance (duck-typed ``chat``)."""

    def __init__(self, inner: Any, config: ProviderConfig, model: str):
        super().__init__()
        self.inner = inner
        self.config = config
        self.name = config.name
        self.model = model
        self.structured_output = config.structured_output
        self.max_tokens = config.max_tokens
        self.temperature = config.temperature
        self.timeout_s = config.timeout_s

    def _response_format(self, schema: dict[str, Any]) -> dict[str, Any] | None:
        if self.structured_output == "json_schema":
            return {"type": "json_schema",
                    "json_schema": {"name": str(schema.get("title") or "answer").replace(" ", "_")[:64],
                                    "schema": grammar_schema(schema)}}
        if self.structured_output == "json_object":
            return {"type": "json_object"}
        return None

    def _call(self, system, user, schema, *, max_tokens, temperature, key):
        inner = self.inner
        sent_extras = False
        sent_native_rf = False
        if isinstance(inner, OpenAICompatProvider):
            extra = dict(self.config.extra)
            extra["temperature"] = temperature
            rf = self._response_format(schema)
            if rf is not None:
                extra["response_format"] = rf
            inner.extra_body = extra
            sent_extras = True
        elif isinstance(inner, LMStudioProvider):
            inner.temperature = temperature
            if self.config.reasoning is not None:
                inner.reasoning = self.config.reasoning
            # D-13: response_format rides the native payload as an
            # attribute; the wrapped provider owns the 400 fallback.
            inner.response_format = self._response_format(schema)
            sent_native_rf = inner.response_format is not None
        elif isinstance(inner, AnthropicProvider):
            inner.temperature = temperature  # D-13: attribute, chat() intact
        old_timeout = os.environ.get("CPEGEN_LLM_TIMEOUT")
        if self.timeout_s is not None and old_timeout is None:
            os.environ["CPEGEN_LLM_TIMEOUT"] = str(self.timeout_s)
        try:
            text = inner.chat(system, user, max_tokens=max_tokens)
        except requests.RequestException as exc:
            raise ProviderError(f"{self.source}: {exc.__class__.__name__}: {exc}") from exc
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise ProviderError(f"{self.source}: malformed response ({exc.__class__.__name__}: {exc})") from exc
        finally:
            if self.timeout_s is not None and old_timeout is None:
                os.environ.pop("CPEGEN_LLM_TIMEOUT", None)
        if sent_extras and not inner.extra_body and self.structured_output != "none":
            # The endpoint answered 400 to the extras and the wrapped provider
            # dropped them for good: from now on this instance is prompt-only.
            self.structured_output = "none"
            self.warnings.append(
                f"{self.source}: endpoint rejected response_format/extras; structured_output "
                "downgraded to none for this run")
        if sent_native_rf and inner.response_format is None and self.structured_output != "none":
            # D-13: the native endpoint 400-rejected response_format and the
            # wrapped provider dropped it for good (same contract as above).
            self.structured_output = "none"
            self.warnings.append(
                f"{self.source}: endpoint rejected response_format; structured_output "
                "downgraded to none for this run")
        usage = getattr(inner, "last_usage", None) or {}
        return text if isinstance(text, str) else str(text), dict(usage)


# -------------------------------------------------------------- offline

class ScriptedProvider(Provider):
    """Replies in order from a list (strings or dicts); tests only. Raises
    :class:`ProviderError` for items that are exceptions."""

    name = "scripted"

    def __init__(self, replies: list[Any], model: str = "script"):
        super().__init__()
        self.replies = list(replies)
        self.model = model
        self.calls: list[dict[str, Any]] = []

    def _call(self, system, user, schema, *, max_tokens, temperature, key):
        self.calls.append({"system": system, "user": user, "key": key,
                           "max_tokens": max_tokens, "temperature": temperature})
        if not self.replies:
            raise ProviderError("scripted: no replies left")
        item = self.replies.pop(0)
        if isinstance(item, BaseException):
            raise ProviderError(f"scripted: {item}")
        text = item if isinstance(item, str) else json.dumps(item)
        return text, {"in": estimate_tokens(system + user), "out": estimate_tokens(text), "reasoning": 0}


_SOURCE_BLOCK = re.compile(r"<<<SOURCE url=(\S+)(?: [^>]*)?>>>\n(.*?)\n<<<END>>>", re.S)
_FIELD = re.compile(r"^(component|input|input_id):\s*(.*)$", re.M)


class MockProvider(Provider):
    """Deterministic offline answer built from the prompt's data block: the
    value is the first input token (vendor), the second (product) or ``a``
    (part), quoted verbatim from the first source that contains it. Proves
    the plumbing end-to-end; it is not a model and not a baseline."""

    name = "mock"
    model = "heuristic"

    def _call(self, system, user, schema, *, max_tokens, temperature, key):
        fields = {m.group(1): m.group(2).strip() for m in _FIELD.finditer(user)}
        component = fields.get("component", "vendor")
        raw_input = fields.get("input", "").strip().strip('"')
        tokens = [t for t in re.split(r"[^a-z0-9]+", raw_input.lower()) if t]
        sources = _SOURCE_BLOCK.findall(user)
        value: str | None
        if component == "part":
            value = "a"
            needle = None
        elif component == "vendor":
            value = tokens[0] if tokens else None
            needle = value
        else:
            value = tokens[1] if len(tokens) > 1 else None
            needle = value
        evidence = []
        for url, body in sources:
            if needle is None:
                if body.strip():
                    evidence.append({"url": url, "snippet": body.strip().splitlines()[0][:120]})
                    break
                continue
            idx = body.lower().find(needle)
            if idx != -1:
                start = max(0, idx - 40)
                snippet = body[start:idx + len(needle) + 40].strip()
                evidence.append({"url": url, "snippet": snippet})
                break
        if value is not None and not evidence:
            value = None
        answer = {"component": component, "value": value,
                  "confidence": 0.6 if value else 0.0, "evidence": evidence,
                  "corrects_candidate": False,
                  "justification": None if value else "mock: no source quotes the token"}
        text = json.dumps(answer)
        return text, {"in": estimate_tokens(system + user), "out": estimate_tokens(text), "reasoning": 0}


class ReplayCapture:
    """Writes a replay file while a live run happens: every accepted or
    failed answer keyed by ``(input_id, component)`` plus the fetch records
    the prompts were built from. Atomic write after every addition."""

    VERSION = 1

    def __init__(self, path: Path | str, *, provider: str = "", model: str = "",
                 task: str = "enrich-l2"):
        self.path = Path(path)
        self.data: dict[str, Any] = {"version": self.VERSION, "task": task,
                                     "provider": provider, "model": model,
                                     "created_at": utc_now(), "answers": {}, "fetch": {},
                                     "search": {}}
        if self.path.is_file():
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
            self.data.setdefault("answers", {})
            self.data.setdefault("fetch", {})
            self.data.setdefault("search", {})

    def add_answer(self, key: tuple[str, str], reply: ProviderReply) -> None:
        input_id, component = key
        self.data["answers"].setdefault(input_id, {})[component] = {
            "text": reply.text, "usage": reply.usage, "model": reply.model,
            "provider": reply.provider, "latency_ms": reply.latency_ms,
            "prompt_sha1": reply.prompt_sha1, "error": reply.error}
        self.save()

    def add_fetch(self, record: dict[str, Any]) -> None:
        self.data["fetch"][hashlib.sha1(record["url"].encode("utf-8")).hexdigest()] = dict(record)
        self.save()

    def add_search(self, input_id: str, record: dict[str, Any]) -> None:
        """One L1 search cache record (§6.3), keyed by ``input_id``
        (session 4a). Never called for an error or an empty result: a
        capture must not be able to prove a search that did not happen."""
        self.data.setdefault("search", {})[str(input_id)] = dict(record)
        self.save()

    def save(self) -> None:
        atomic_write_text(self.path, json.dumps(self.data, ensure_ascii=False, indent=1) + "\n")


class ReplayProvider(Provider):
    """Answers from a capture file, keyed by ``(input_id, component)``.
    Usage is replayed from the capture (so the ledger shows what the
    original run cost); a missing key is a :class:`ProviderError`; a prompt
    whose sha1 differs from the captured one is reported in ``warnings``."""

    name = "replay"

    def __init__(self, path: Path | str):
        super().__init__()
        self.path = Path(path)
        if not self.path.is_file():
            raise ProviderError(f"replay file not found: {self.path}")
        self.data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(self.data, dict) or "answers" not in self.data:
            raise ProviderError(f"{self.path}: not a replay capture (no 'answers')")
        orig = f"{self.data.get('provider') or 'unknown'}/{self.data.get('model') or 'unknown'}"
        self.model = orig
        self.mismatches: list[str] = []

    def fetch_records(self) -> dict[str, dict[str, Any]]:
        return dict(self.data.get("fetch") or {})

    def search_records(self) -> dict[str, dict[str, Any]]:
        """The captured L1 searches, keyed by ``input_id`` — what
        :class:`cpeops.search.base.ReplaySearch` serves (session 4a)."""
        return dict(self.data.get("search") or {})

    def _call(self, system, user, schema, *, max_tokens, temperature, key):
        if key is None:
            raise ProviderError("replay: call without a (input_id, component) key")
        input_id, component = key
        entry = (self.data["answers"].get(input_id) or {}).get(component)
        if entry is None:
            raise ProviderError(f"replay: no answer for {input_id}/{component} in {self.path.name}")
        expected = entry.get("prompt_sha1")
        actual = prompt_sha1(system, user)
        if expected and expected != actual:
            note = f"replay: prompt for {input_id}/{component} differs from the capture ({actual[:8]} != {expected[:8]})"
            self.mismatches.append(note)
            self.warnings.append(note)
        usage = entry.get("usage") or {}
        return str(entry.get("text") or ""), {"in": usage.get("in", 0), "out": usage.get("out", 0),
                                             "reasoning": usage.get("reasoning", 0)}


# --------------------------------------------------------------- factory

def build_provider(config: ProviderConfig, model: str | None, *,
                   replay_path: Path | str | None = None) -> Provider:
    """Instantiate the provider described by ``config``. Secrets are read
    from the environment variable the config names, never from the file."""
    if config.type == "mock":
        return MockProvider()
    if config.type == "replay":
        path = replay_path or (os.environ.get(config.path_env) if config.path_env else None)
        if not path:
            raise ConfigError(f"providers.{config.name}: replay needs a path "
                              f"(--replay or ${config.path_env or 'CPEGEN_REPLAY_FILE'})")
        return ReplayProvider(path)
    if not model:
        raise ConfigError(f"providers.{config.name}: a model id is required for type {config.type}")
    api_key = os.environ.get(config.api_key_env) if config.api_key_env else None
    if config.type == "openai-compatible":
        inner = OpenAICompatProvider(model=model, base_url=config.base_url, api_key=api_key or "none")
        inner.system_suffix = ""
        inner.extra_body = dict(config.extra)
        return ChatAdapter(inner, config, model)
    if config.type == "lmstudio":
        inner = LMStudioProvider(model=model, base_url=config.base_url)
        inner.temperature = config.temperature
        if config.reasoning is not None:
            inner.reasoning = config.reasoning
        return ChatAdapter(inner, config, model)
    if config.type == "anthropic":
        if not api_key:
            raise ConfigError(f"providers.{config.name}: "
                              f"${env_name_for_display(config.api_key_env or 'ANTHROPIC_API_KEY')} is not set")
        inner = AnthropicProvider(model=model, api_key=api_key)
        return ChatAdapter(inner, config, model)
    raise ConfigError(f"providers.{config.name}: unsupported type {config.type!r}")


def provider_for_task(settings: Settings, task_name: str, *,
                      provider_override: str | None = None,
                      model_override: str | None = None,
                      replay_path: Path | str | None = None) -> tuple[Provider, TaskConfig]:
    """The provider a task is configured to use (``tasks.<name>`` →
    ``providers.<provider>``), with optional overrides from the CLI."""
    task = settings.task(task_name)
    if replay_path:
        provider = ReplayProvider(replay_path)
        return provider, TaskConfig(task.name, "replay", provider.model, task.retries)
    pname = provider_override or task.provider
    if pname == "none":
        raise ConfigError(f"tasks.{task_name}: provider is 'none' (deterministic task, no model)")
    pconf = settings.provider(pname)
    model = model_override or task.model
    provider = build_provider(pconf, model)
    return provider, TaskConfig(task.name, pname, provider.model, task.retries)


__all__ = [
    "Provider", "ProviderError", "ProviderReply", "ChatAdapter", "MockProvider",
    "ScriptedProvider", "ReplayProvider", "ReplayCapture", "build_provider",
    "provider_for_task", "prompt_sha1", "grammar_schema", "extract_json_object",
    "estimate_tokens", "request_timeout",
]
