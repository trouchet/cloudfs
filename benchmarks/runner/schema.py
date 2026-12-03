"""Validation of results against ``benchmarks/schema/result-<version>.json``.

Results are written with ``SCHEMA_VERSION``; documents of every version in
``SUPPORTED_VERSIONS`` are read, each against the schema of its own version.

The benchmark framework depends only on the Python standard library, so this
module carries a small validator for the subset of JSON Schema (draft
2020-12) that the result schema uses.  A schema that uses any other keyword is
refused (``SchemaError``) rather than half-checked.  When the ``jsonschema``
package happens to be installed, the tests also check the schema with it.

Supported: ``type`` (one or a list), ``const``, ``enum``, ``required``,
``properties``, ``additionalProperties`` (bool or schema), ``items``,
``minimum``, ``minLength``, ``pattern``, ``oneOf``, local ``$ref``
(``#/$defs/...``), and the annotations ``$schema``, ``$id``, ``$defs``,
``title``, ``description``, ``format`` (not checked).
"""

import functools
import json
import os
import re

try:  # Optional: only used by the tests, as a cross-check.
    import jsonschema  # noqa: F401

    HAVE_JSONSCHEMA = True
except ImportError:
    HAVE_JSONSCHEMA = False

SCHEMA_VERSION = "1.2"
SUPPORTED_VERSIONS = ("1.0", "1.1", "1.2")
SCHEMA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "schema")


def result_schema_path(version=SCHEMA_VERSION):
    return os.path.join(SCHEMA_DIR, f"result-{version}.json")


RESULT_SCHEMA_PATH = result_schema_path()

_ANNOTATIONS = {"$schema", "$id", "$defs", "title", "description", "format"}
_ASSERTIONS = {
    "type",
    "const",
    "enum",
    "required",
    "properties",
    "additionalProperties",
    "items",
    "minimum",
    "minLength",
    "pattern",
    "oneOf",
    "$ref",
}
_SUPPORTED = _ANNOTATIONS | _ASSERTIONS

_TYPES = {
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str),
    "boolean": lambda v: isinstance(v, bool),
    "null": lambda v: v is None,
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
}


class SchemaError(Exception):
    """The schema uses something this validator does not implement."""


@functools.lru_cache(maxsize=None)
def _load(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def load_result_schema(version=SCHEMA_VERSION):
    return _load(result_schema_path(version))


def check_supported(schema, where="#"):
    """Raise SchemaError if the schema uses an unsupported keyword anywhere."""
    if isinstance(schema, bool):
        return
    for key, value in schema.items():
        if key not in _SUPPORTED:
            raise SchemaError(f"{where}: unsupported keyword {key!r}")
        if key == "$ref" and not value.startswith("#/$defs/"):
            raise SchemaError(f"{where}: only local #/$defs/ references are supported, got {value!r}")
        if key in ("properties", "$defs"):
            for name, sub in value.items():
                check_supported(sub, f"{where}/{key}/{name}")
        elif key in ("items", "additionalProperties") and isinstance(value, dict):
            check_supported(value, f"{where}/{key}")
        elif key == "oneOf":
            for i, sub in enumerate(value):
                check_supported(sub, f"{where}/oneOf/{i}")


def _resolve(root, ref):
    node = root
    for part in ref[2:].split("/"):
        node = node[part]
    return node


def _validate(instance, schema, root, path, out):
    if schema is True:
        return
    if schema is False:
        out.append(f"{path}: not allowed")
        return
    for key in schema:
        if key not in _SUPPORTED:
            raise SchemaError(f"unsupported keyword {key!r}")
    if "$ref" in schema:
        _validate(instance, _resolve(root, schema["$ref"]), root, path, out)
    if "type" in schema:
        types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_TYPES[t](instance) for t in types):
            out.append(f"{path}: expected {' or '.join(types)}, got {type(instance).__name__} {instance!r}")
            return
    if "const" in schema and not _equal(instance, schema["const"]):
        out.append(f"{path}: must be {schema['const']!r}, got {instance!r}")
    if "enum" in schema and not any(_equal(instance, e) for e in schema["enum"]):
        out.append(f"{path}: must be one of {schema['enum']!r}, got {instance!r}")
    if "oneOf" in schema:
        matches = sum(1 for sub in schema["oneOf"] if not _collect(instance, sub, root, path))
        if matches != 1:
            out.append(f"{path}: must match exactly one schema of oneOf, matches {matches}")
    if _TYPES["number"](instance) and "minimum" in schema and instance < schema["minimum"]:
        out.append(f"{path}: must be >= {schema['minimum']}, got {instance!r}")
    if isinstance(instance, str):
        if "minLength" in schema and len(instance) < schema["minLength"]:
            out.append(f"{path}: must have at least {schema['minLength']} characters")
        if "pattern" in schema and not re.search(schema["pattern"], instance):
            out.append(f"{path}: {instance!r} does not match {schema['pattern']!r}")
    if isinstance(instance, list) and "items" in schema:
        for i, item in enumerate(instance):
            _validate(item, schema["items"], root, f"{path}[{i}]", out)
    if isinstance(instance, dict):
        for name in schema.get("required", []):
            if name not in instance:
                out.append(f"{path}: missing required property {name!r}")
        props = schema.get("properties", {})
        extra = schema.get("additionalProperties", True)
        for name, value in instance.items():
            if name in props:
                _validate(value, props[name], root, f"{path}.{name}", out)
            elif extra is False:
                out.append(f"{path}.{name}: unexpected property")
            else:
                _validate(value, extra, root, f"{path}.{name}", out)


def _equal(a, b):
    # JSON equality: true is not 1.
    return type(a) is type(b) and a == b if isinstance(a, bool) or isinstance(b, bool) else a == b


def _collect(instance, schema, root, path):
    out = []
    _validate(instance, schema, root, path, out)
    return out


def errors(instance, schema, root=None):
    """Every way ``instance`` violates ``schema``, as ``"$.path: message"`` strings."""
    return _collect(instance, schema, schema if root is None else root, "$")


def result_errors(document, kind):
    """Errors of a ``run.json`` (``kind="run"``), ``samples.jsonl`` line (``kind="sample"``) or ``ops.jsonl`` line (``kind="op"``, 1.2).

    The document is checked against the schema of its own ``schema_version``
    when that version is supported, otherwise against the current one.
    """
    version = document.get("schema_version") if isinstance(document, dict) else None
    root = load_result_schema(version if version in SUPPORTED_VERSIONS else SCHEMA_VERSION)
    return errors(document, root["$defs"][kind], root)
