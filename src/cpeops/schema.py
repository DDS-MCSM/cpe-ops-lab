"""Minimal JSON-Schema (draft 2020-12 subset) validator.

ARCHITECTURE.md §11.6: no new runtime dependency, so cpe-ops validates
its own schemas (``lib/schemas/*.json``) and every model answer with this
module, and the dev test suite cross-checks it against ``jsonschema`` on a
corpus of valid and invalid instances.

Supported keywords
------------------
``type`` (string or list), ``const``, ``enum``, ``required``,
``properties``, ``additionalProperties`` (bool or schema), ``items``,
``minItems``/``maxItems``, ``minLength``/``maxLength``, ``pattern``
(unanchored search, like the spec), ``minimum``/``maximum``,
``exclusiveMinimum``/``exclusiveMaximum``, ``multipleOf``, ``$ref``
(local JSON pointers only), ``allOf``/``anyOf``/``oneOf``/``not``,
``if``/``then``/``else``. ``format``, ``default``, ``title``,
``description``, ``$schema``, ``$id`` are accepted and ignored (the
reference validator also ignores ``format`` unless a format checker is
attached).

Any other keyword raises :class:`SchemaError` at first use: a schema
using a construct this module does not understand must not validate
silently as if it did.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_IGNORED = {"$schema", "$id", "title", "description", "default", "format",
            "examples", "$comment", "$defs", "definitions", "deprecated"}
_KNOWN = _IGNORED | {
    "type", "const", "enum", "required", "properties", "additionalProperties",
    "items", "minItems", "maxItems", "minLength", "maxLength", "pattern",
    "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
    "$ref", "allOf", "anyOf", "oneOf", "not", "if", "then", "else",
}


class SchemaError(ValueError):
    """The schema itself is outside the supported subset or malformed."""


@dataclass(frozen=True)
class ValidationError:
    path: str      # JSON pointer to the offending instance node
    message: str

    def __str__(self) -> str:
        return f"{self.path or '/'}: {self.message}"


def load_schema(path: Path | str) -> dict:
    with open(path, encoding="utf-8") as fh:
        schema = json.load(fh)
    if not isinstance(schema, dict):
        raise SchemaError(f"{path}: top-level schema must be an object")
    return schema


def validate(instance: Any, schema: dict, root: dict | None = None) -> list[ValidationError]:
    """Return every violation found (empty list = valid)."""
    v = _Validator(root if root is not None else schema)
    errors: list[ValidationError] = []
    v.check(instance, schema, "", errors)
    return errors


def is_valid(instance: Any, schema: dict, root: dict | None = None) -> bool:
    return not validate(instance, schema, root)


def subschema(root: dict, pointer: str) -> dict:
    """Resolve ``#/$defs/name``-style pointers against ``root``."""
    return _Validator(root).resolve(pointer)


# ------------------------------------------------------------------ core

def _type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    raise SchemaError(f"unsupported instance type {type(value).__name__}")


def _is_type(value: Any, expected: str) -> bool:
    actual = _type_name(value)
    if expected == "number":
        return actual in ("number", "integer")
    if expected == "integer":
        if actual == "integer":
            return True
        return actual == "number" and math.isfinite(value) and value == int(value)
    return actual == expected


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _equal(a: Any, b: Any) -> bool:
    """JSON equality: 1 == 1.0 but True != 1."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if _is_number(a) and _is_number(b):
        return a == b
    if type(a) is not type(b):
        return False
    if isinstance(a, list):
        return len(a) == len(b) and all(_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_equal(a[k], b[k]) for k in a)
    return a == b


class _Validator:
    def __init__(self, root: dict):
        self.root = root
        self._re: dict[str, re.Pattern] = {}

    def resolve(self, ref: str) -> dict:
        if not ref.startswith("#"):
            raise SchemaError(f"only local $ref pointers are supported, got {ref!r}")
        node: Any = self.root
        for raw in ref[1:].split("/"):
            if raw == "":
                continue
            token = raw.replace("~1", "/").replace("~0", "~")
            if isinstance(node, list):
                node = node[int(token)]
            elif isinstance(node, dict) and token in node:
                node = node[token]
            else:
                raise SchemaError(f"unresolvable $ref {ref!r}")
        if not isinstance(node, (dict, bool)):
            raise SchemaError(f"$ref {ref!r} does not point at a schema")
        return node

    def _pattern(self, pattern: str) -> re.Pattern:
        compiled = self._re.get(pattern)
        if compiled is None:
            try:
                compiled = re.compile(pattern)
            except re.error as exc:
                raise SchemaError(f"invalid pattern {pattern!r}: {exc}") from exc
            self._re[pattern] = compiled
        return compiled

    def ok(self, instance: Any, schema: Any, path: str) -> bool:
        scratch: list[ValidationError] = []
        self.check(instance, schema, path, scratch)
        return not scratch

    def check(self, instance: Any, schema: Any, path: str, errors: list[ValidationError]) -> None:
        if schema is True:
            return
        if schema is False:
            errors.append(ValidationError(path, "schema is false"))
            return
        if not isinstance(schema, dict):
            raise SchemaError(f"schema at {path or '/'} must be an object or boolean")
        unknown = set(schema) - _KNOWN
        if unknown:
            raise SchemaError(f"unsupported keyword(s) {sorted(unknown)} in schema at {path or '/'}")

        if "$ref" in schema:
            self.check(instance, self.resolve(schema["$ref"]), path, errors)

        if "type" in schema:
            expected = schema["type"]
            types = expected if isinstance(expected, list) else [expected]
            if not any(_is_type(instance, t) for t in types):
                errors.append(ValidationError(
                    path, f"expected type {'/'.join(types)}, got {_type_name(instance)}"))
        if "const" in schema and not _equal(instance, schema["const"]):
            errors.append(ValidationError(path, f"expected const {schema['const']!r}"))
        if "enum" in schema and not any(_equal(instance, v) for v in schema["enum"]):
            errors.append(ValidationError(path, f"{instance!r} is not one of {schema['enum']!r}"))

        if isinstance(instance, str):
            if "minLength" in schema and len(instance) < schema["minLength"]:
                errors.append(ValidationError(path, f"shorter than {schema['minLength']}"))
            if "maxLength" in schema and len(instance) > schema["maxLength"]:
                errors.append(ValidationError(path, f"longer than {schema['maxLength']}"))
            if "pattern" in schema and not self._pattern(schema["pattern"]).search(instance):
                errors.append(ValidationError(path, f"{instance!r} does not match {schema['pattern']!r}"))

        if _is_number(instance):
            if "minimum" in schema and instance < schema["minimum"]:
                errors.append(ValidationError(path, f"{instance} < minimum {schema['minimum']}"))
            if "maximum" in schema and instance > schema["maximum"]:
                errors.append(ValidationError(path, f"{instance} > maximum {schema['maximum']}"))
            if "exclusiveMinimum" in schema and instance <= schema["exclusiveMinimum"]:
                errors.append(ValidationError(path, f"{instance} <= exclusiveMinimum {schema['exclusiveMinimum']}"))
            if "exclusiveMaximum" in schema and instance >= schema["exclusiveMaximum"]:
                errors.append(ValidationError(path, f"{instance} >= exclusiveMaximum {schema['exclusiveMaximum']}"))
            if "multipleOf" in schema:
                q = instance / schema["multipleOf"]
                if not math.isfinite(q) or abs(q - round(q)) > 1e-9:
                    errors.append(ValidationError(path, f"{instance} is not a multiple of {schema['multipleOf']}"))

        if isinstance(instance, list):
            if "minItems" in schema and len(instance) < schema["minItems"]:
                errors.append(ValidationError(path, f"fewer than {schema['minItems']} items"))
            if "maxItems" in schema and len(instance) > schema["maxItems"]:
                errors.append(ValidationError(path, f"more than {schema['maxItems']} items"))
            if "items" in schema:
                for i, item in enumerate(instance):
                    self.check(item, schema["items"], f"{path}/{i}", errors)

        if isinstance(instance, dict):
            for key in schema.get("required", []):
                if key not in instance:
                    errors.append(ValidationError(path, f"missing required property {key!r}"))
            props = schema.get("properties", {})
            for key, sub in props.items():
                if key in instance:
                    self.check(instance[key], sub, f"{path}/{key}", errors)
            if "additionalProperties" in schema:
                extra = schema["additionalProperties"]
                for key in instance:
                    if key in props:
                        continue
                    if extra is False:
                        errors.append(ValidationError(path, f"unexpected property {key!r}"))
                    elif extra is not True:
                        self.check(instance[key], extra, f"{path}/{key}", errors)

        for sub in schema.get("allOf", []):
            self.check(instance, sub, path, errors)
        if "anyOf" in schema and not any(self.ok(instance, s, path) for s in schema["anyOf"]):
            errors.append(ValidationError(path, "does not match any of anyOf"))
        if "oneOf" in schema and sum(self.ok(instance, s, path) for s in schema["oneOf"]) != 1:
            errors.append(ValidationError(path, "does not match exactly one of oneOf"))
        if "not" in schema and self.ok(instance, schema["not"], path):
            errors.append(ValidationError(path, "matches a forbidden schema (not)"))
        if "if" in schema:
            branch = "then" if self.ok(instance, schema["if"], path) else "else"
            if branch in schema:
                self.check(instance, schema[branch], path, errors)
