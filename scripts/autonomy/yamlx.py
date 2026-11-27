"""Strict YAML/JSON input and JSON Schema validation for untrusted model output."""
from __future__ import annotations

import json

import yaml
from jsonschema import Draft202012Validator
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

from .store import PACKAGE

MAX_PAYLOAD = 256 * 1024
MAX_DEPTH = 32
SCHEMA_DIR = PACKAGE / "schemas"
BASE = "ma://schemas/"


class Invalid(ValueError):
    """A submitted document violates its contract."""


class StrictLoader(yaml.SafeLoader):
    pass


def _unique_mapping(loader, node):
    out = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node)
        if not isinstance(key, str) or key in out:
            raise Invalid("Mapping keys must be distinct strings")
        out[key] = loader.construct_object(value_node)
    return out


StrictLoader.add_constructor("tag:yaml.org,2002:map", _unique_mapping)


def load(text: str):
    """Parse YAML or JSON into plain JSON data or raise :class:`Invalid`."""
    if not isinstance(text, str):
        raise Invalid("Expected text")
    if len(text.encode("utf-8")) > MAX_PAYLOAD:
        raise Invalid("Payload too large")
    try:
        depth = 0
        for token in yaml.scan(text):
            if isinstance(
                token,
                (yaml.tokens.AliasToken, yaml.tokens.AnchorToken, yaml.tokens.TagToken),
            ):
                raise Invalid("YAML aliases, anchors and explicit tags are not allowed")
            if isinstance(
                token,
                (
                    yaml.tokens.BlockMappingStartToken,
                    yaml.tokens.BlockSequenceStartToken,
                    yaml.tokens.FlowMappingStartToken,
                    yaml.tokens.FlowSequenceStartToken,
                ),
            ):
                depth += 1
                if depth > MAX_DEPTH:
                    raise Invalid(f"Payload nesting exceeds {MAX_DEPTH} levels")
            if isinstance(
                token,
                (
                    yaml.tokens.BlockEndToken,
                    yaml.tokens.FlowMappingEndToken,
                    yaml.tokens.FlowSequenceEndToken,
                ),
            ):
                depth -= 1
        data = yaml.load(text, Loader=StrictLoader)
        json.dumps(data, allow_nan=False)
        return data
    except (yaml.YAMLError, TypeError, OverflowError, ValueError) as exc:
        if isinstance(exc, Invalid):
            raise
        raise Invalid("Invalid YAML/JSON data") from exc


def _absolutize(node):
    """Rewrite sibling references such as ``common#/$defs/ref`` to package URIs."""
    if isinstance(node, dict):
        out = {}
        for key, value in node.items():
            if key == "$ref" and isinstance(value, str) and not value.startswith(("ma://", "#")):
                name, _, fragment = value.partition("#")
                out[key] = BASE + name + (("#" + fragment) if fragment else "")
            else:
                out[key] = _absolutize(value)
        return out
    if isinstance(node, list):
        return [_absolutize(item) for item in node]
    return node


_schemas: dict[str, dict] = {}
_registry: Registry | None = None
_validators: dict[str, Draft202012Validator] = {}


def _load_all() -> None:
    global _registry
    resources = []
    for path in sorted(SCHEMA_DIR.glob("*.yaml")):
        schema = _absolutize(load(path.read_text(encoding="utf-8")))
        schema_id = schema.get("$id", "")
        if not schema_id.startswith(BASE) or schema_id.endswith("/"):
            raise Invalid(f"Schema needs a package $id without trailing slash: {path.name}")
        Draft202012Validator.check_schema(schema)
        _schemas[schema_id[len(BASE) :]] = schema
        resources.append(
            (schema_id, Resource.from_contents(schema, default_specification=DRAFT202012))
        )
    _registry = Registry().with_resources(resources)


def schemas() -> dict[str, dict]:
    """Every packaged schema keyed by ``$id``; loaded once and meta-validated."""
    if _registry is None:
        _load_all()
    return _schemas


def validator(name: str) -> Draft202012Validator:
    cached = _validators.get(name)
    if cached is None:
        if name not in schemas():
            raise Invalid(f"Unknown schema: {name}")
        cached = _validators[name] = Draft202012Validator(_schemas[name], registry=_registry)
    return cached


def validate(name: str, instance) -> None:
    """Raise :class:`Invalid` unless ``instance`` conforms to schema ``name``."""
    errors = sorted(validator(name).iter_errors(instance), key=lambda e: list(e.path))
    if errors:
        first = errors[0]
        where = "/".join(str(part) for part in first.absolute_path) or "$"
        raise Invalid(f"{where}: {first.message[:300]}")


def _lookup(ref: str) -> dict:
    resolved = _registry.resolver().lookup(ref)
    return resolved.contents


def expand(schema, seen: frozenset = frozenset()):
    """The schema with every reference inlined, so a reader needs no registry to apply it."""
    if isinstance(schema, dict):
        if "$ref" in schema:
            ref = schema["$ref"]
            if ref in seen:
                raise Invalid(f"Circular reference: {ref}")
            merged = dict(expand(_lookup(ref), seen | {ref}))
            merged.update({key: expand(value, seen) for key, value in schema.items() if key != "$ref"})
            return merged
        return {key: expand(value, seen) for key, value in schema.items()}
    if isinstance(schema, list):
        return [expand(item, seen) for item in schema]
    return schema


def _walk(schema: dict, instance, path: str, found: list) -> None:
    if not isinstance(schema, dict):
        return
    if "$ref" in schema:
        _walk(_lookup(schema["$ref"]), instance, path, found)
        return
    kind = schema.get("x-ref")
    if kind:
        values = [instance] if isinstance(instance, str) else instance if isinstance(instance, list) else []
        for index, item in enumerate(values):
            if isinstance(item, str):
                found.append((path if isinstance(instance, str) else f"{path}[{index}]", kind, item))
        return
    for keyword in ("oneOf", "anyOf", "allOf"):
        for branch in schema.get(keyword, ()):
            _walk(branch, instance, path, found)
    if not isinstance(instance, (dict, list)):
        return
    for key, sub in schema.get("properties", {}).items():
        if key in instance:
            _walk(sub, instance[key], f"{path}.{key}", found)
    if "items" in schema and isinstance(instance, list):
        for index, item in enumerate(instance):
            _walk(schema["items"], item, f"{path}[{index}]", found)
    extra = schema.get("additionalProperties")
    if isinstance(extra, dict) and isinstance(instance, dict):
        for key, item in instance.items():
            if key not in schema.get("properties", {}):
                _walk(extra, item, f"{path}.{key}", found)


def references(name: str, instance) -> list[tuple[str, str, str]]:
    """Every ``(path, x-ref kind, value)`` the schema declares for this instance."""
    schemas()
    found: list[tuple[str, str, str]] = []
    _walk(_schemas[name], instance, "$", found)
    return found
