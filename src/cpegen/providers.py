"""LLM chat providers - the provider seam (F10.8 split of ``extractor.py``).

The duck type every provider implements (frozen surface, ARCHITECTURE.md
§2.2): ``chat(system, user, max_tokens)`` / ``complete(title)`` /
``last_usage`` / ``name``. ``cpeops.providers.ChatAdapter`` wraps these
instances; docs/ideas/cpeops-ideal.md names this seam as the future
plugin edge - a new endpoint is a new class here (or an entry in
``PROVIDERS``), never a change to the callers.

Providers:
- ``anthropic``  - Claude via the Anthropic Messages API (ANTHROPIC_API_KEY)
- ``openai``     - any OpenAI-compatible endpoint: OpenAI, Ollama,
                   LM Studio, vLLM... (OPENAI_BASE_URL, OPENAI_API_KEY)
- ``lmstudio``   - LM Studio native REST API (reasoning control)
- ``mock``       - deterministic offline heuristic, for tests and dry runs
- ``replay``     - pre-computed extractions from a JSON file
"""

from __future__ import annotations

import json
import os
import re

import requests

DEFAULT_ANTHROPIC_MODEL = "claude-haiku-4-5"


def request_timeout(default: float) -> float:
    """HTTP read timeout for one model call. ``CPEGEN_LLM_TIMEOUT`` overrides
    the per-provider default (seen live 2026-08-21: a local qwen3-8b at
    ~13 tok/s needs well over 120 s for a 1500-token budget)."""
    try:
        return float(os.environ.get("CPEGEN_LLM_TIMEOUT", "") or default)
    except ValueError:
        return default
DEFAULT_OPENAI_MODEL = "gpt-4o-mini"


class AnthropicProvider:
    """Claude via the Anthropic Messages API."""

    name = "anthropic"

    #: D-13 (2026-09-01): a temperature set as an attribute goes into the
    #: payload; ``None`` keeps the API default. The ``chat()`` signature —
    #: the frozen duck type — does not change.
    temperature: float | None = None

    def __init__(self, model: str | None = None, api_key: str | None = None):
        self.model = model or os.environ.get("CPEGEN_MODEL", DEFAULT_ANTHROPIC_MODEL)
        self.api_key = api_key or os.environ.get("ANTHROPIC_API_KEY")
        if not self.api_key:
            raise RuntimeError("ANTHROPIC_API_KEY is not set")

    def chat(self, system: str, user: str, max_tokens: int = 300) -> str:
        payload = {
            "model": self.model,
            "max_tokens": max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": user}],
        }
        if self.temperature is not None:
            payload["temperature"] = self.temperature
        resp = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": self.api_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json=payload,
            timeout=request_timeout(60),
        )
        resp.raise_for_status()
        data = resp.json()
        usage = data.get("usage", {})
        self.last_usage = {"in": usage.get("input_tokens", 0),
                           "out": usage.get("output_tokens", 0)}
        return data["content"][0]["text"]

    def complete(self, title: str) -> str:
        from .extractor import SYSTEM_PROMPT  # lazy: extractor imports us
        return self.chat(SYSTEM_PROMPT, f"Title: {title!r}")


class OpenAICompatProvider:
    """Any OpenAI-compatible chat endpoint (OpenAI, Ollama, LM Studio, vLLM).

    Two knobs for local reasoning models (Phase 7 lesson: gemma-4 ships
    with reasoning ON by default; a trivial title then costs 17 s instead
    of 3 s, and when the thinking eats the whole ``max_tokens`` budget the
    content comes back empty and the row dies as an extraction error):

    - ``CPEGEN_OPENAI_EXTRA`` — JSON merged into every request body,
      e.g. ``{"reasoning": "off"}`` for LM Studio. If the server rejects
      it with a 400 (models not detected as reasoning-capable refuse the
      field), the extras are dropped for this provider instance and the
      call is retried bare — one matrix run can mix both model kinds.
    - ``CPEGEN_SYSTEM_SUFFIX`` — appended to every system prompt,
      e.g. `` /no_think`` for Qwen3-family soft switching.
    """

    name = "openai"

    def __init__(self, model: str | None = None, base_url: str | None = None,
                 api_key: str | None = None):
        self.model = model or os.environ.get("CPEGEN_MODEL", DEFAULT_OPENAI_MODEL)
        self.base_url = (base_url or os.environ.get(
            "OPENAI_BASE_URL", "https://api.openai.com/v1")).rstrip("/")
        self.api_key = api_key or os.environ.get("OPENAI_API_KEY", "none")
        extra = os.environ.get("CPEGEN_OPENAI_EXTRA", "")
        self.extra_body: dict = json.loads(extra) if extra else {}
        self.system_suffix = os.environ.get("CPEGEN_SYSTEM_SUFFIX", "")

    def _post(self, payload: dict):
        return requests.post(
            f"{self.base_url}/chat/completions",
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "content-type": "application/json",
            },
            json=payload,
            timeout=request_timeout(120),
        )

    def chat(self, system: str, user: str, max_tokens: int = 300) -> str:
        if self.system_suffix:
            system = system + self.system_suffix
        payload = {
            "model": self.model,
            "max_tokens": max_tokens,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            **self.extra_body,
        }
        resp = self._post(payload)
        if resp.status_code == 400 and self.extra_body:
            # e.g. LM Studio: "does not support reasoning configuration"
            # on models it does not detect as reasoning-capable. Drop the
            # extras for this model and carry on.
            self.extra_body = {}
            payload = {k: v for k, v in payload.items()
                       if k in ("model", "max_tokens", "messages")}
            resp = self._post(payload)
        resp.raise_for_status()
        data = resp.json()
        usage = data.get("usage") or {}
        details = usage.get("completion_tokens_details") or {}
        self.last_usage = {"in": usage.get("prompt_tokens", 0),
                           "out": usage.get("completion_tokens", 0),
                           "reasoning": details.get("reasoning_tokens", 0)}
        return data["choices"][0]["message"]["content"]

    def complete(self, title: str) -> str:
        from .extractor import SYSTEM_PROMPT  # lazy: extractor imports us
        return self.chat(SYSTEM_PROMPT, f"Title: {title!r}")


class LMStudioProvider:
    """LM Studio native REST API (``/api/v1/chat``).

    The OpenAI-compat layer accepts ``"reasoning": "off"`` but ignores it
    for hybrid-reasoning models (observed live with gemma-4-e4b: with the
    flag sent, sampling still decided whether the model thought, and rows
    kept dying by ``length``). The native endpoint honours it, reports
    ``reasoning_output_tokens`` explicitly, and lets us disable chat
    persistence (``store: false`` — the default would save every
    benchmark request into the user's chat history).

    Knobs: ``CPEGEN_REASONING`` (default ``off``; accepts off/low/medium/
    high/on) and ``CPEGEN_TEMPERATURE`` (default ``0`` — greedy decoding
    for reproducible benchmark runs).
    """

    name = "lmstudio"

    def __init__(self, model: str | None = None, base_url: str | None = None):
        self.model = model or os.environ.get("CPEGEN_MODEL", "")
        if not self.model:
            raise RuntimeError("lmstudio provider needs a model key "
                               "(--model or CPEGEN_MODEL)")
        base = base_url or os.environ.get("LMSTUDIO_BASE_URL",
                                          "http://127.0.0.1:1234")
        self.base_url = base.rstrip("/").removesuffix("/v1")
        self.reasoning = os.environ.get("CPEGEN_REASONING", "off")
        self.temperature = float(os.environ.get("CPEGEN_TEMPERATURE", "0"))

    #: Qwen3's documented "soft switch": a ``/no_think`` marker in the user
    #: turn disables thinking for hybrid models that LM Studio does NOT
    #: detect as reasoning-capable (so ``reasoning: off`` is rejected with
    #: a 400 and the model then thinks unbounded — seen live 2026-08-21 with
    #: qwen3-8b: 1498 of 1500 tokens of reasoning, no answer). Applied only
    #: after that exact rejection and only when reasoning was wanted off.
    NO_THINK_MARKER = "/no_think"
    no_think = False

    #: D-13 (2026-09-01): a response_format dict set as an attribute goes
    #: into the native payload (grammar-constrained decoding); ``None``
    #: sends nothing. Same 400 fallback as the other extras below — an
    #: endpoint that rejects it drops it for this instance, and JSON stays
    #: enforced by prompt + code validation. ``chat()`` unchanged.
    response_format: dict | None = None

    def chat(self, system: str, user: str, max_tokens: int = 300) -> str:
        if self.no_think:
            user = f"{user}\n{self.NO_THINK_MARKER}"
        payload = {
            "model": self.model,
            "system_prompt": system,
            "input": user,
            "max_output_tokens": max_tokens,
            "temperature": self.temperature,
            "store": False,
            "stream": False,
        }
        if self.reasoning is not None:
            payload["reasoning"] = self.reasoning
        if self.response_format is not None:
            payload["response_format"] = self.response_format
        resp = requests.post(f"{self.base_url}/api/v1/chat",
                             json=payload, timeout=request_timeout(120))
        if resp.status_code == 400 and "response_format" in payload:
            # D-13: same quirk-handling as the reasoning extra — drop the
            # rejected field for this instance and retry once bare.
            self.response_format = None
            payload.pop("response_format")
            resp = requests.post(f"{self.base_url}/api/v1/chat",
                                 json=payload, timeout=request_timeout(120))
        if resp.status_code == 400 and "reasoning" in payload:
            # Same quirk as the OpenAI-compat layer, seen live on
            # qwen3-4b-instruct-2507: models without a reasoning
            # capability reject the field ("does not expose reasoning
            # configuration"). Drop it for this instance and retry —
            # a pure instruct model cannot overthink anyway... but a
            # hybrid one (qwen3-8b) CAN, so when reasoning was wanted off
            # fall back to the prompt-level soft switch.
            wanted_off = str(payload["reasoning"]).lower() == "off"
            self.reasoning = None
            payload.pop("reasoning")
            if wanted_off and not self.no_think:
                self.no_think = True
                payload["input"] = f"{user}\n{self.NO_THINK_MARKER}"
            resp = requests.post(f"{self.base_url}/api/v1/chat",
                                 json=payload, timeout=request_timeout(120))
        resp.raise_for_status()
        data = resp.json()
        stats = data.get("stats") or {}
        self.last_usage = {
            "in": stats.get("input_tokens", 0),
            "out": stats.get("total_output_tokens", 0),
            "reasoning": stats.get("reasoning_output_tokens", 0),
        }
        parts = []
        for item in data.get("output", []):
            if item.get("type") == "message":
                content = item.get("content", "")
                if isinstance(content, list):  # multi-part content
                    content = "".join(
                        p.get("text", "") for p in content
                        if isinstance(p, dict))
                parts.append(content)
        return "\n".join(parts)

    def complete(self, title: str) -> str:
        from .extractor import SYSTEM_PROMPT  # lazy: extractor imports us
        return self.chat(SYSTEM_PROMPT, f"Title: {title!r}")


class MockProvider:
    """Deterministic offline extractor for tests and plumbing dry runs.

    Simple positional heuristic over the gold-set title shape
    (vendor product... version [suffix] [for target]); NOT a baseline,
    only proves the pipeline end-to-end without network access.
    """

    name = "mock"

    _VERSION_RE = re.compile(r"^v?\d+(\.\d+)*([a-z0-9._-]*)$")
    _UPDATE_WORDS = {"beta", "alpha", "rc", "release", "build", "sp", "patch"}

    def complete(self, title: str) -> str:
        text = title.strip().lower()
        target_sw = None
        m = re.search(r"\bfor ([a-z0-9._+-]+)\s*$", text)
        if m:
            target_sw = m.group(1)
            text = text[: m.start()].strip()

        tokens = text.split()
        version = None
        update = None
        ver_idx = None
        for i, tok in enumerate(tokens):
            if self._VERSION_RE.match(tok) and any(c.isdigit() for c in tok):
                version = tok
                ver_idx = i
                break
        if ver_idx is not None:
            rest = tokens[ver_idx + 1 :]
            if rest and rest[0].rstrip("0123456789") in self._UPDATE_WORDS:
                update = " ".join(rest[:1])
            tokens = tokens[:ver_idx]

        vendor = tokens[0] if tokens else None
        product = " ".join(tokens[1:]) if len(tokens) > 1 else None
        return json.dumps(
            {
                "vendor": vendor,
                "product": product,
                "version": version,
                "update": update,
                "target_sw": target_sw,
                "confidence": 0.5,
            }
        )


class ReplayProvider:
    """Replays pre-computed extractions from a JSON file: {title: entities}.

    Enables reproducible benchmark reruns and offline validation runs
    (e.g. extractions produced once by an expensive model, or by a human).
    Path comes from --model, or the CPEGEN_REPLAY_FILE env variable.
    """

    name = "replay"

    def __init__(self, model: str | None = None):
        from pathlib import Path
        path = model or os.environ.get("CPEGEN_REPLAY_FILE", "")
        if not path:
            raise RuntimeError(
                "replay provider needs a JSON path (--model or CPEGEN_REPLAY_FILE)")
        self.path = Path(path)
        self._data: dict = json.loads(self.path.read_text(encoding="utf-8"))

    def complete(self, title: str) -> str:
        entry = self._data.get(title)
        if entry is None:
            return "{}"  # -> extraction error: title absent from replay file
        return json.dumps(entry)


PROVIDERS = {
    "anthropic": AnthropicProvider,
    "openai": OpenAICompatProvider,
    "lmstudio": LMStudioProvider,
    "mock": MockProvider,
    "replay": ReplayProvider,
}


def get_provider(name: str | None = None, model: str | None = None):
    """Instantiate a provider by name (or CPEGEN_PROVIDER, default anthropic)."""
    name = (name or os.environ.get("CPEGEN_PROVIDER", "anthropic")).lower()
    if name not in PROVIDERS:
        raise ValueError(f"unknown provider {name!r}; choose from {sorted(PROVIDERS)}")
    if name == "mock":
        return MockProvider()
    return PROVIDERS[name](model=model)
