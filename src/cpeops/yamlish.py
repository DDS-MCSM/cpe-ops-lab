"""Minimal YAML reader for cpe-ops' own configuration files.

Why this exists: the runtime dependency policy is "stdlib + requests"
(ROADMAP, "Què NO fem"), and ``templates/states.yml``, ``config/*.yml``
are YAML. Rather than adding PyYAML at runtime, this module reads the
**subset** those files use, and the test suite cross-checks it against
PyYAML on the real files whenever PyYAML is installed (same pattern as
:mod:`cpeops.schema` vs ``jsonschema``, ARCHITECTURE.md §11.6).

Supported subset
----------------
- comments (``#`` outside quotes), blank lines
- block mappings ``key: value`` / ``key:`` + nested block
- block sequences ``- item`` / ``- key: value`` (+ continuation lines)
- flow collections ``{a: b, c: [x, y]}`` / ``[a, b]`` (may span lines)
- scalars: ``"double"``, ``'single'``, plain; YAML 1.1 booleans
  (``true/false/yes/no/on/off``, any case), ``null``/``~``/empty, ints,
  floats; everything else is a string

Not supported (raises :class:`YamlError`): anchors/aliases, tags, block
scalars (``|``, ``>``), multi-document streams, complex keys, tabs as
indentation. A file that needs them is a file that should not exist in
this repository.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any


class YamlError(ValueError):
    """Raised for any construct outside the supported subset."""


_BOOL_TRUE = {"true", "yes", "on"}
_BOOL_FALSE = {"false", "no", "off"}
_NULL = {"null", "~", ""}
_INT_RE = re.compile(r"^[-+]?(0|[1-9][0-9_]*)$")
# YAML 1.1 (PyYAML) floats: a dot is mandatory, so ``1e3`` stays a string.
_FLOAT_RE = re.compile(
    r"^[-+]?(\d[\d_]*\.[\d_]*([eE][-+]?\d+)?|\.[\d_]+([eE][-+]?\d+)?)$")
_SPECIAL_FLOAT = {".inf": float("inf"), "-.inf": float("-inf"),
                  "+.inf": float("inf"), ".nan": float("nan")}


def load(path: Path | str) -> Any:
    """Parse one YAML file. Returns ``None`` for an empty document."""
    with open(path, encoding="utf-8") as fh:
        return loads(fh.read())


def loads(text: str) -> Any:
    lines = _logical_lines(text)
    if not lines:
        return None
    node, nxt = _parse_block(lines, 0, lines[0][0])
    if nxt != len(lines):
        ln = lines[nxt][2]
        raise YamlError(f"line {ln}: unexpected content at indent "
                        f"{lines[nxt][0]} (bad indentation?)")
    return node


# ------------------------------------------------------------------ lines

def _strip_comment(raw: str) -> str:
    """Drop a trailing ``# comment`` that is outside quotes."""
    quote = None
    for i, ch in enumerate(raw):
        if quote:
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
        elif ch == "#" and (i == 0 or raw[i - 1] in " \t"):
            return raw[:i].rstrip()
    return raw.rstrip()


def _logical_lines(text: str) -> list[tuple[int, str, int]]:
    """``(indent, content, line_number)`` for every non-blank line, with
    flow collections that span several physical lines joined into one."""
    out: list[tuple[int, str, int]] = []
    physical = text.splitlines()
    i = 0
    while i < len(physical):
        raw = physical[i]
        i += 1
        if raw.startswith("---") or raw.startswith("..."):
            if out:
                raise YamlError(f"line {i}: multi-document streams are not supported")
            continue
        content = _strip_comment(raw)
        if not content.strip():
            continue
        stripped = content.lstrip(" ")
        if stripped.startswith("\t") or "\t" in content[: len(content) - len(stripped)]:
            raise YamlError(f"line {i}: tabs are not allowed as indentation")
        indent = len(content) - len(stripped)
        start_line = i
        # join continuation lines of an unbalanced flow collection
        while _flow_depth(stripped) > 0 and i < len(physical):
            more = _strip_comment(physical[i]).strip()
            i += 1
            if more:
                stripped += " " + more
        if _flow_depth(stripped) != 0:
            raise YamlError(f"line {start_line}: unbalanced flow collection")
        if stripped.startswith("&") or stripped.startswith("*") or stripped.startswith("!"):
            raise YamlError(f"line {start_line}: anchors, aliases and tags are not supported")
        out.append((indent, stripped, start_line))
    return out


def _flow_depth(s: str) -> int:
    depth = 0
    quote = None
    for ch in s:
        if quote:
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
    return depth


# ------------------------------------------------------------------ blocks

def _parse_block(lines, i: int, indent: int):
    indent_i, text, _ = lines[i]
    if indent_i != indent:
        raise YamlError(f"line {lines[i][2]}: expected indent {indent}, got {indent_i}")
    if text == "-" or text.startswith("- "):
        return _parse_sequence(lines, i, indent)
    return _parse_mapping(lines, i, indent)


def _parse_sequence(lines, i: int, indent: int):
    items: list[Any] = []
    while i < len(lines) and lines[i][0] == indent and (
            lines[i][1] == "-" or lines[i][1].startswith("- ")):
        _, text, ln = lines[i]
        rest = text[1:].lstrip(" ")
        if not rest:
            # "-" alone: the item is the nested block on the next lines
            if i + 1 < len(lines) and lines[i + 1][0] > indent:
                node, i = _parse_block(lines, i + 1, lines[i + 1][0])
            else:
                node, i = None, i + 1
            items.append(node)
            continue
        # "- key: v" / "- scalar": re-read the remainder as a block at the
        # column where it starts, so continuation lines line up with it
        inner_indent = indent + (len(text) - len(rest))
        patched = list(lines)
        patched[i] = (inner_indent, rest, ln)
        if _looks_like_mapping_entry(rest) or rest.startswith("- "):
            node, i = _parse_block(patched, i, inner_indent)
        else:
            node, i = _scalar(rest, ln), i + 1
        items.append(node)
    return items, i


def _parse_mapping(lines, i: int, indent: int):
    mapping: dict[str, Any] = {}
    while i < len(lines) and lines[i][0] == indent:
        _, text, ln = lines[i]
        if text == "-" or text.startswith("- "):
            break
        key, value = _split_key(text, ln)
        if key in mapping:
            raise YamlError(f"line {ln}: duplicate key {key!r}")
        i += 1
        if value == "":
            if i < len(lines) and (lines[i][0] > indent or (
                    lines[i][0] == indent and (lines[i][1] == "-" or lines[i][1].startswith("- ")))):
                node, i = _parse_block(lines, i, lines[i][0])
            else:
                node = None
        else:
            node = _scalar(value, ln)
            if i < len(lines) and lines[i][0] > indent:
                raise YamlError(f"line {lines[i][2]}: unexpected indented block after scalar value")
        mapping[key] = node
    if i < len(lines) and lines[i][0] > indent:
        raise YamlError(f"line {lines[i][2]}: bad indentation")
    return mapping, i


def _looks_like_mapping_entry(text: str) -> bool:
    try:
        _split_key(text, 0)
        return True
    except YamlError:
        return False


def _split_key(text: str, ln: int) -> tuple[str, str]:
    """Split ``key: value`` at the first ``:`` followed by space/end that is
    outside quotes and outside flow brackets."""
    if text[0] in "[{":
        raise YamlError(f"line {ln}: flow collection where a mapping key was expected")
    quote = None
    depth = 0
    for idx, ch in enumerate(text):
        if quote:
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"') and idx == 0:
            quote = ch
            continue
        if ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
        elif ch == ":" and depth == 0 and (idx + 1 == len(text) or text[idx + 1] == " "):
            key = text[:idx].strip()
            if not key:
                raise YamlError(f"line {ln}: empty mapping key")
            if key[0] in ("'", '"'):
                key = _unquote(key, ln)
            return key, text[idx + 1:].strip()
    raise YamlError(f"line {ln}: expected 'key: value', got {text!r}")


# ----------------------------------------------------------------- scalars

def _unquote(s: str, ln: int) -> str:
    q = s[0]
    if len(s) < 2 or s[-1] != q:
        raise YamlError(f"line {ln}: unterminated quoted string {s!r}")
    body = s[1:-1]
    if q == "'":
        return body.replace("''", "'")
    return (body.replace("\\\\", "\x00").replace('\\"', '"').replace("\\n", "\n")
            .replace("\\t", "\t").replace("\x00", "\\"))


def _plain(s: str) -> Any:
    low = s.lower()
    if low in _NULL:
        return None
    if low in _BOOL_TRUE:
        return True
    if low in _BOOL_FALSE:
        return False
    if s in _SPECIAL_FLOAT:
        return _SPECIAL_FLOAT[s]
    if _INT_RE.match(s):
        return int(s.replace("_", ""))
    if _FLOAT_RE.match(s):
        return float(s.replace("_", ""))
    return s


def _scalar(s: str, ln: int) -> Any:
    s = s.strip()
    if not s:
        return None
    if s[0] in "[{":
        value, pos = _parse_flow(s, 0, ln)
        if s[pos:].strip():
            raise YamlError(f"line {ln}: trailing text after flow collection")
        return value
    if s[0] in ("'", '"'):
        return _unquote(s, ln)
    if s.startswith("|") or s.startswith(">"):
        raise YamlError(f"line {ln}: block scalars are not supported")
    if s[0] in "&*!":
        raise YamlError(f"line {ln}: anchors, aliases and tags are not supported")
    return _plain(s)


def _parse_flow(s: str, pos: int, ln: int) -> tuple[Any, int]:
    opener = s[pos]
    closer = "}" if opener == "{" else "]"
    pos += 1
    if opener == "{":
        out: Any = {}
    else:
        out = []
    while True:
        pos = _skip_ws(s, pos)
        if pos >= len(s):
            raise YamlError(f"line {ln}: unterminated flow collection")
        if s[pos] == closer:
            return out, pos + 1
        if opener == "{":
            key, pos = _flow_token(s, pos, ln, stop=":,}")
            pos = _skip_ws(s, pos)
            if pos < len(s) and s[pos] == ":":
                pos = _skip_ws(s, pos + 1)
                if s[pos] in "[{":
                    value, pos = _parse_flow(s, pos, ln)
                else:
                    value, pos = _flow_token(s, pos, ln, stop=",}")
            else:
                value = None
            out[str(key)] = value
        else:
            if s[pos] in "[{":
                value, pos = _parse_flow(s, pos, ln)
            else:
                value, pos = _flow_token(s, pos, ln, stop=",]")
            out.append(value)
        pos = _skip_ws(s, pos)
        if pos < len(s) and s[pos] == ",":
            pos += 1
        elif pos < len(s) and s[pos] == closer:
            continue
        else:
            raise YamlError(f"line {ln}: expected ',' or '{closer}' in flow collection")


def _skip_ws(s: str, pos: int) -> int:
    while pos < len(s) and s[pos] == " ":
        pos += 1
    return pos


def _flow_token(s: str, pos: int, ln: int, stop: str) -> tuple[Any, int]:
    if s[pos] in ("'", '"'):
        q = s[pos]
        end = pos + 1
        while end < len(s):
            if s[end] == q:
                if q == "'" and end + 1 < len(s) and s[end + 1] == "'":
                    end += 2
                    continue
                break
            if q == '"' and s[end] == "\\":
                end += 1
            end += 1
        if end >= len(s):
            raise YamlError(f"line {ln}: unterminated quoted string in flow collection")
        return _unquote(s[pos:end + 1], ln), end + 1
    end = pos
    while end < len(s):
        ch = s[end]
        if ch in stop and not (ch == ":" and end + 1 < len(s) and s[end + 1] not in " ,}]"):
            break
        end += 1
    return _plain(s[pos:end].strip()), end
