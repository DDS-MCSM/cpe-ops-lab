"""URL fetch + readability-style text extraction for L2 context (ARCHITECTURE.md §4.4, §6.4).

Cache record ``data/cache/fetch/<sha1(url)>.json``::

    {url, fetched_at, status, content_type, text, tokens_estimate, truncated}

Rules (code, not policy):

- ``status != 200`` (or a non-text content type) is cached with empty
  ``text`` so the URL is not fetched again, and L2 never receives it.
- A transport failure (timeout, DNS, connection) caches **nothing**: the
  URL may be retried later; the caller sees ``status = 0`` and an empty
  text, and writes nothing into the record.
- Extraction is stdlib ``html.parser``: script/style/nav/footer/header/
  aside/form/noscript/svg/template dropped, text grouped by block-level
  element, link-heavy and tiny blocks discarded when denser ones exist,
  the densest blocks kept (document order) up to ``cache_max_tokens``.
- The prompt cap (``fetch.max_tokens``, ≈ 3k for all sources together)
  is applied by the prompt builder with :func:`clip_to_tokens`; the cache
  keeps more so the cap can change without refetching.
- No network in tests: ``Fetcher(http=...)`` takes any callable returning
  ``(status, content_type, body_text)``.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable

import requests

from .records import atomic_write_text, utc_now

FETCH_FIELDS = ("url", "fetched_at", "status", "content_type", "text", "tokens_estimate", "truncated")
_DROP = {"script", "style", "noscript", "nav", "footer", "header", "aside", "form",
         "svg", "template", "iframe", "button", "select", "option", "canvas"}
_BLOCK = {"p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "td", "th", "tr", "section",
          "article", "main", "pre", "blockquote", "dt", "dd", "br", "table", "ul", "ol",
          "figcaption", "summary", "details", "hr", "title", "body"}
_HEADING = {"h1", "h2", "h3"}
_MIN_BLOCK_CHARS = 40
_MAX_LINK_DENSITY = 0.5
_TEXT_TYPES = ("text/html", "application/xhtml", "text/plain", "text/markdown", "application/xml", "text/xml")

HttpFn = Callable[[str, float, str], tuple[int, str, str]]


def estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4) if text else 0


def clip_to_tokens(text: str, max_tokens: int) -> tuple[str, bool]:
    """Cut ``text`` at a whitespace boundary so it estimates ≤ ``max_tokens``."""
    if max_tokens <= 0:
        return "", bool(text)
    limit = max_tokens * 4
    if len(text) <= limit:
        return text, False
    cut = text.rfind(" ", 0, limit)
    if cut < limit // 2:
        cut = limit
    return text[:cut].rstrip(), True


def url_key(url: str) -> str:
    return hashlib.sha1(url.encode("utf-8")).hexdigest()


# Typography fold (decision 2026-08-24, session 3, ARCHITECTURE.md §11.12).
# The verbatim evidence check compares a model's quote with the cached
# page text; models normalise typographic quotes and dashes to ASCII, and
# a page's ``“free speech”`` then never matches ``"free speech"`` (live
# smoke, Notepad++). The fold is deterministic, documented and applied
# to BOTH sides: it is still a verbatim check modulo typography — no case
# folding, no stemming, no punctuation removal.
_FOLD_MAP = {
    0x2018: "'", 0x2019: "'", 0x201A: "'", 0x201B: "'", 0x2032: "'", 0x2035: "'",   # single quotes / primes
    0x201C: '"', 0x201D: '"', 0x201E: '"', 0x201F: '"', 0x2033: '"', 0x2036: '"',   # double quotes / primes
    0x00AB: '"', 0x00BB: '"', 0x2039: "'", 0x203A: "'",                              # guillemets
    0x2010: "-", 0x2011: "-", 0x2012: "-", 0x2013: "-", 0x2014: "-", 0x2015: "-",   # hyphen/dash family
    0x2212: "-", 0x2043: "-",                                                        # minus, hyphen bullet
    0x00A0: " ", 0x2007: " ", 0x202F: " ", 0x2009: " ", 0x200A: " ", 0x2002: " ",  # NBSP & thin/figure spaces
    0x2003: " ", 0x2004: " ", 0x2005: " ", 0x2006: " ", 0x2008: " ", 0x3000: " ",
    0x200B: "", 0xFEFF: "",                                                          # zero-width space, BOM
    0x2026: "...",                                                                   # ellipsis
}
_WS = re.compile(r"\s+")


def fold_typography(text: str) -> str:
    """Curly quotes/apostrophes → ASCII, the dash family → ``-``, NBSP and
    friends → space, whitespace collapsed to single spaces, trimmed.
    Case is untouched. Idempotent."""
    if not text:
        return ""
    return _WS.sub(" ", text.translate(_FOLD_MAP)).strip()


def contains_verbatim(snippet: str, text: str) -> bool:
    """The verbatim-modulo-typography substring check used for evidence:
    non-empty ``snippet`` folded is a substring of ``text`` folded."""
    if not snippet or not text:
        return False
    return fold_typography(snippet) in fold_typography(text)


class _TextExtractor(HTMLParser):
    """Collect text blocks with their link-character count."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[tuple[str, int, bool]] = []   # text, link chars, is heading
        self._buf: list[str] = []
        self._link_chars = 0
        self._drop_depth = 0
        self._in_link = 0
        self._heading = 0
        self._title: list[str] = []
        self._in_title = False

    def _flush(self) -> None:
        text = re.sub(r"\s+", " ", "".join(self._buf)).strip()
        if text:
            self.blocks.append((text, self._link_chars, self._heading > 0))
        self._buf = []
        self._link_chars = 0

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in _DROP:
            self._drop_depth += 1
            return
        if self._drop_depth:
            return
        if tag == "title":
            self._in_title = True
        if tag in _BLOCK:
            self._flush()
        if tag in _HEADING:
            self._heading += 1
        if tag == "a":
            self._in_link += 1

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in _DROP:
            self._drop_depth = max(0, self._drop_depth - 1)
            return
        if self._drop_depth:
            return
        if tag == "title":
            self._in_title = False
        if tag in _BLOCK:
            self._flush()
        if tag in _HEADING:
            self._heading = max(0, self._heading - 1)
        if tag == "a":
            self._in_link = max(0, self._in_link - 1)

    def handle_data(self, data):
        if self._drop_depth:
            return
        if self._in_title:
            self._title.append(data)
        self._buf.append(data)
        if self._in_link:
            self._link_chars += len(data.strip())

    def close(self):
        super().close()
        self._flush()

    @property
    def title(self) -> str:
        return re.sub(r"\s+", " ", "".join(self._title)).strip()


def extract_text(html: str, *, max_tokens: int = 12000) -> str:
    """Readable text of an HTML page (see module doc). Plain text input is
    returned whitespace-normalized."""
    if "<" not in html:
        text = re.sub(r"[ \t]+", " ", html).strip()
        return clip_to_tokens(text, max_tokens)[0]
    parser = _TextExtractor()
    try:
        parser.feed(html)
        parser.close()
    except Exception:          # html.parser is lenient; anything else = unreadable
        return ""
    blocks = parser.blocks
    if not blocks:
        return ""
    dense = [(i, t) for i, (t, links, heading) in enumerate(blocks)
             if (len(t) >= _MIN_BLOCK_CHARS or (heading and len(t) >= 3))
             and links / max(1, len(t)) <= _MAX_LINK_DENSITY]
    if not dense:
        dense = [(i, t) for i, (t, _, _) in enumerate(blocks)]
    title = parser.title
    keep: list[tuple[int, str]] = []
    budget = max_tokens * 4 - (len(title) + 1 if title else 0)
    # densest first to fill the budget, then back to document order
    for i, t in sorted(dense, key=lambda it: -len(it[1])):
        if budget <= 0:
            break
        if len(t) > budget:
            t = clip_to_tokens(t, budget // 4)[0]
            if not t:
                break
        keep.append((i, t))
        budget -= len(t) + 1
    keep.sort()
    lines = [t for _, t in keep]
    if title and (not lines or lines[0] != title):
        lines.insert(0, title)
    # de-duplicate consecutive identical blocks (menus repeated in body)
    out: list[str] = []
    for line in lines:
        if not out or out[-1] != line:
            out.append(line)
    return "\n".join(out)


def default_http(url: str, timeout_s: float, user_agent: str) -> tuple[int, str, str]:
    """The one place that touches the network. Raises ``requests``
    exceptions on transport failure (the caller maps them to status 0)."""
    resp = requests.get(url, timeout=timeout_s, headers={"User-Agent": user_agent},
                        allow_redirects=True)
    ctype = resp.headers.get("content-type", "") or ""
    if not resp.encoding or resp.encoding.lower() == "iso-8859-1":
        resp.encoding = resp.apparent_encoding or "utf-8"
    return resp.status_code, ctype, resp.text


@dataclass
class FetchCache:
    directory: Path

    def path_for(self, url: str) -> Path:
        return self.directory / f"{url_key(url)}.json"

    def get(self, url: str) -> dict[str, Any] | None:
        path = self.path_for(url)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return None
        if not isinstance(data, dict) or data.get("url") != url:
            return None
        return data

    def put(self, record: dict[str, Any]) -> Path:
        missing = [f for f in FETCH_FIELDS if f not in record]
        if missing:
            raise ValueError(f"fetch record missing {missing}")
        path = self.path_for(record["url"])
        atomic_write_text(path, json.dumps({f: record[f] for f in FETCH_FIELDS},
                                           ensure_ascii=False, indent=1) + "\n")
        return path


def fetch_record(url: str, status: int, content_type: str, text: str, *,
                 now: datetime | None = None, truncated: bool = False) -> dict[str, Any]:
    return {"url": url, "fetched_at": utc_now(now), "status": int(status),
            "content_type": content_type or "", "text": text,
            "tokens_estimate": estimate_tokens(text), "truncated": bool(truncated)}


def readable(record: dict[str, Any] | None) -> bool:
    """What L2 may receive: status 200 and non-empty text."""
    return bool(record) and record.get("status") == 200 and bool((record.get("text") or "").strip())


@dataclass
class Fetcher:
    """Fetch through the cache. ``http`` is injectable (tests never hit the
    network); ``cache_max_tokens`` bounds what the cache keeps per URL."""

    cache: FetchCache
    timeout_s: float = 20.0
    user_agent: str = "cpe-ops/0.1"
    cache_max_tokens: int = 12000
    http: HttpFn = default_http
    clock: Callable[[], datetime] | None = None

    def fetch(self, url: str, *, refresh: bool = False) -> dict[str, Any]:
        if not refresh:
            cached = self.cache.get(url)
            if cached is not None:
                return cached
        now = self.clock() if self.clock else None
        try:
            status, ctype, body = self.http(url, self.timeout_s, self.user_agent)
        except (requests.RequestException, OSError, ValueError) as exc:
            # transport failure: nothing cached, nothing written anywhere
            return {**fetch_record(url, 0, "", "", now=now), "error": f"{exc.__class__.__name__}: {exc}"}
        text = ""
        truncated = False
        main_type = (ctype or "").split(";")[0].strip().lower()
        if status == 200 and (not main_type or main_type.startswith(_TEXT_TYPES)):
            extracted = extract_text(body or "", max_tokens=self.cache_max_tokens)
            text, truncated = clip_to_tokens(extracted, self.cache_max_tokens)
        record = fetch_record(url, status, ctype, text, now=now, truncated=truncated)
        self.cache.put(record)
        return record


class ReplayFetcher:
    """Serves fetch records from a replay capture (``fetch`` section,
    keyed by sha1(url)); anything absent is an unavailable source."""

    def __init__(self, records: dict[str, dict[str, Any]]):
        self.records = {k: dict(v) for k, v in (records or {}).items()}

    def fetch(self, url: str, *, refresh: bool = False) -> dict[str, Any]:
        rec = self.records.get(url_key(url))
        if rec is None:
            return {**fetch_record(url, 0, "", ""), "error": "replay: url not in capture"}
        return rec


__all__ = ["FetchCache", "Fetcher", "ReplayFetcher", "extract_text", "clip_to_tokens",
           "estimate_tokens", "fetch_record", "readable", "url_key", "unescape"]
