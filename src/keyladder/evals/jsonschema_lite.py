"""A small JSON Schema subset validator for fixture checks (no third-party dependency).

Supported keywords: ``type`` (incl. lists), ``properties``, ``required``, ``additionalProperties`` (bool or
schema), ``items``, ``minItems``, ``maxItems``, ``enum``, ``const``, ``minimum``, ``maximum``,
``minLength``, ``maxLength``, ``anyOf``, ``oneOf``, ``allOf``. Unknown keywords are ignored, so this is a
*necessary* check only: it can miss violations of keywords it does not implement, and it says so in
``docs/evaluation.md``.
"""

from __future__ import annotations

from typing import Any

_TYPES: dict[str, tuple[type, ...]] = {
    "object": (dict,),
    "array": (list,),
    "string": (str,),
    "boolean": (bool,),
    "null": (type(None),),
}


def _is_type(value: Any, name: str) -> bool:
    if name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if name == "number":
        return isinstance(value, int | float) and not isinstance(value, bool)
    types = _TYPES.get(name)
    return True if types is None else isinstance(value, types)


def validate(instance: Any, schema: Any, path: str = "$", depth: int = 0) -> list[str]:
    """Return a list of violations (empty = valid)."""
    if depth > 32 or not isinstance(schema, dict):
        return []
    errors: list[str] = []
    typ = schema.get("type")
    if typ is not None:
        names = typ if isinstance(typ, list) else [typ]
        if not any(_is_type(instance, str(n)) for n in names):
            return [f"{path}: expected {'/'.join(map(str, names))}, got {type(instance).__name__}"]
    if "const" in schema and instance != schema["const"]:
        errors.append(f"{path}: expected const {schema['const']!r}")
    if isinstance(schema.get("enum"), list) and instance not in schema["enum"]:
        errors.append(f"{path}: {instance!r} not in enum")
    if isinstance(instance, dict):
        raw_props = schema.get("properties")
        props: dict[str, Any] = raw_props if isinstance(raw_props, dict) else {}
        for name in schema.get("required") or []:
            if name not in instance:
                errors.append(f"{path}: missing required property {name!r}")
        extra = schema.get("additionalProperties", True)
        for key, value in instance.items():
            if key in props:
                errors.extend(validate(value, props[key], f"{path}.{key}", depth + 1))
            elif extra is False:
                errors.append(f"{path}: unexpected property {key!r}")
            elif isinstance(extra, dict):
                errors.extend(validate(value, extra, f"{path}.{key}", depth + 1))
    if isinstance(instance, list):
        if isinstance(schema.get("minItems"), int) and len(instance) < schema["minItems"]:
            errors.append(f"{path}: fewer than {schema['minItems']} items")
        if isinstance(schema.get("maxItems"), int) and len(instance) > schema["maxItems"]:
            errors.append(f"{path}: more than {schema['maxItems']} items")
        if isinstance(schema.get("items"), dict):
            for i, item in enumerate(instance):
                errors.extend(validate(item, schema["items"], f"{path}[{i}]", depth + 1))
    if isinstance(instance, str):
        if isinstance(schema.get("minLength"), int) and len(instance) < schema["minLength"]:
            errors.append(f"{path}: shorter than {schema['minLength']}")
        if isinstance(schema.get("maxLength"), int) and len(instance) > schema["maxLength"]:
            errors.append(f"{path}: longer than {schema['maxLength']}")
    if _is_type(instance, "number"):
        if isinstance(schema.get("minimum"), int | float) and instance < schema["minimum"]:
            errors.append(f"{path}: below minimum {schema['minimum']}")
        if isinstance(schema.get("maximum"), int | float) and instance > schema["maximum"]:
            errors.append(f"{path}: above maximum {schema['maximum']}")
    for sub in schema.get("allOf") or []:
        errors.extend(validate(instance, sub, path, depth + 1))
    for key in ("anyOf", "oneOf"):
        options = schema.get(key)
        if isinstance(options, list) and options:
            matches = sum(1 for o in options if not validate(instance, o, path, depth + 1))
            if matches == 0 or (key == "oneOf" and matches > 1):
                errors.append(f"{path}: does not match {key}")
    return errors
