"""A small JSON-Schema checker for model output, and schema rewrites for providers.

Headstart asks every model for one JSON object described by a schema. Claude Code enforces the schema
itself. Other providers differ in what they enforce (and local models often enforce nothing), so the
answer is always checked here before any other code sees it. Only the keywords Headstart's own
schemas use are understood: type, properties, required, items, enum, minimum, maximum.
"""
from __future__ import annotations

import copy
from typing import Any

_TYPES = {
    "object": dict, "array": list, "string": str, "boolean": bool,
    "integer": int, "number": (int, float), "null": type(None),
}


def _is(value: Any, name: str) -> bool:
    if name in ("integer", "number") and isinstance(value, bool):
        return False
    if name == "integer" and isinstance(value, float):
        return value.is_integer()
    return isinstance(value, _TYPES.get(name, object))


def problems(value: Any, schema: dict, path: str = "answer", limit: int = 8) -> list[str]:
    """Why `value` does not fit `schema`. Empty list = it fits."""
    out: list[str] = []
    _check(value, schema or {}, path, out, limit)
    return out


def _check(value: Any, schema: dict, path: str, out: list[str], limit: int) -> None:
    if len(out) >= limit:
        return
    t = schema.get("type")
    if t:
        names = t if isinstance(t, list) else [t]
        if not any(_is(value, n) for n in names):
            out.append(f"{path} should be {' or '.join(names)}, not {type(value).__name__}")
            return
    if "enum" in schema and value not in schema["enum"]:
        out.append(f"{path} must be one of {schema['enum']}, not {value!r}")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            out.append(f"{path} is below {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            out.append(f"{path} is above {schema['maximum']}")
    if isinstance(value, dict):
        for key in schema.get("required") or []:
            if key not in value:
                out.append(f"{path}.{key} is missing")
        for key, sub in (schema.get("properties") or {}).items():
            if key in value:
                _check(value[key], sub, f"{path}.{key}", out, limit)
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        for i, item in enumerate(value):
            _check(item, schema["items"], f"{path}[{i}]", out, limit)


def coerce(value: Any, schema: dict) -> Any:
    """Forgive the harmless slips weaker models make, without inventing content: a whole number sent
    as 78.0 or "78", a boolean sent as "true", a single string where a list of strings is asked for,
    and null for an optional field (dropped). Anything else is left for `problems` to report."""
    t = schema.get("type")
    names = t if isinstance(t, list) else ([t] if t else [])
    if isinstance(value, dict) and (not names or "object" in names):
        props = schema.get("properties") or {}
        required = set(schema.get("required") or [])
        out = {}
        for k, v in value.items():
            sub = props.get(k)
            if v is None and sub is not None and k not in required and "null" not in _names(sub):
                continue
            out[k] = coerce(v, sub) if isinstance(sub, dict) else v
        return out
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        return [coerce(v, schema["items"]) for v in value]
    if "array" in names and isinstance(value, str) and _names(schema.get("items") or {}) == ["string"]:
        return [value] if value.strip() else []
    if "integer" in names and not isinstance(value, bool):
        if isinstance(value, float) and value.is_integer():
            return int(value)
        if isinstance(value, str) and value.strip().lstrip("-").isdigit():
            return int(value.strip())
    if "boolean" in names and isinstance(value, str) and value.strip().lower() in ("true", "false"):
        return value.strip().lower() == "true"
    return value


def _names(schema: dict) -> list[str]:
    t = (schema or {}).get("type")
    return t if isinstance(t, list) else ([t] if t else [])


_UNSUPPORTED = ("minimum", "maximum", "multipleOf", "minLength", "maxLength", "minItems", "maxItems",
                "uniqueItems", "pattern")


def strict(schema: dict) -> dict | None:
    """The schema rewritten for a provider's strict structured-output mode: every object closed with
    additionalProperties false and numeric/length limits removed (they are still checked here
    afterwards). None when the schema has an open object (no listed properties), which strict modes
    cannot express; the caller then asks for JSON in the prompt instead."""
    s = copy.deepcopy(schema)
    return s if _strict(s) else None


def _strict(s: dict) -> bool:
    for k in _UNSUPPORTED:
        s.pop(k, None)
    names = _names(s)
    if "object" in names:
        if not s.get("properties"):
            return False
        s["additionalProperties"] = False
        for sub in s["properties"].values():
            if isinstance(sub, dict) and not _strict(sub):
                return False
    if "array" in names:
        items = s.get("items")
        if not isinstance(items, dict) or not _strict(items):
            return False
    return True
