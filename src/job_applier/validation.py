"""Turn untrusted JSON (from LLMs or config files) into typed dataclasses.

No third-party packages, so this is a small replacement for pydantic:

* ``from_dict(cls, data)`` builds a dataclass, checking every field's type and
  raising ``ValidationError`` with a path like ``requirements[2].status``.
* ``schema_of(cls)`` produces a strict JSON schema for the same dataclass, which
  providers use to constrain output (Ollama ``format``, Gemini ``responseSchema``,
  Claude ``output_config.format``, OpenAI ``response_format``).
* ``extract_json(text)`` pulls the first JSON object out of a model reply that
  may be wrapped in prose or a ```json fence.
"""

from __future__ import annotations

import dataclasses
import json
import types
import typing
from enum import Enum
from typing import Any, TypeVar, get_args, get_origin, get_type_hints

T = TypeVar("T")


class ValidationError(ValueError):
    pass


# ------------------------------------------------------------------------- parsing


def from_dict(cls: type[T], data: Any, *, path: str = "$") -> T:
    """Recursively build ``cls`` from ``data``. Unknown keys are ignored.

    Missing fields fall back to the dataclass default; a missing field with no
    default is an error.
    """
    if not dataclasses.is_dataclass(cls):
        raise TypeError(f"{cls!r} is not a dataclass")
    if not isinstance(data, dict):
        raise ValidationError(f"{path}: expected object, got {type(data).__name__}")
    hints = get_type_hints(cls)
    kwargs: dict[str, Any] = {}
    for f in dataclasses.fields(cls):
        if not f.init:
            continue
        if f.name in data:
            kwargs[f.name] = _coerce(hints[f.name], data[f.name], f"{path}.{f.name}")
        elif f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING:
            raise ValidationError(f"{path}.{f.name}: missing required field")
    return cls(**kwargs)


def _coerce(tp: Any, value: Any, path: str) -> Any:
    origin = get_origin(tp)

    if tp is Any:
        return value

    # Optional[X] / X | None
    if origin in (typing.Union, types.UnionType):
        args = get_args(tp)
        if value is None and type(None) in args:
            return None
        errors = []
        for arg in args:
            if arg is type(None):
                continue
            try:
                return _coerce(arg, value, path)
            except ValidationError as e:
                errors.append(str(e))
        raise ValidationError(f"{path}: no union member matched ({'; '.join(errors)})")

    if origin is typing.Literal:
        if value not in get_args(tp):
            raise ValidationError(f"{path}: {value!r} not one of {get_args(tp)}")
        return value

    if origin is list:
        if not isinstance(value, list):
            raise ValidationError(f"{path}: expected list, got {type(value).__name__}")
        (item_tp,) = get_args(tp) or (Any,)
        return [_coerce(item_tp, v, f"{path}[{i}]") for i, v in enumerate(value)]

    if origin is dict:
        if not isinstance(value, dict):
            raise ValidationError(f"{path}: expected object, got {type(value).__name__}")
        key_tp, val_tp = get_args(tp) or (str, Any)
        return {
            _coerce(key_tp, k, f"{path}.<key>"): _coerce(val_tp, v, f"{path}.{k}")
            for k, v in value.items()
        }

    if isinstance(tp, type) and issubclass(tp, Enum):
        # Models sometimes vary the case ("Met" vs "met"); accept that.
        candidates = [value, value.lower()] if isinstance(value, str) else [value]
        for c in candidates:
            try:
                return tp(c)
            except ValueError:
                pass
        raise ValidationError(f"{path}: {value!r} not one of {[m.value for m in tp]}")

    if dataclasses.is_dataclass(tp):
        return from_dict(tp, value, path=path)

    if tp is bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value.lower() in ("true", "false"):
            return value.lower() == "true"
        raise ValidationError(f"{path}: expected bool, got {value!r}")

    if tp is int:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or int(value) != value:
            raise ValidationError(f"{path}: expected int, got {value!r}")
        return int(value)

    if tp is float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValidationError(f"{path}: expected number, got {value!r}")
        return float(value)

    if tp is str:
        if not isinstance(value, str):
            raise ValidationError(f"{path}: expected string, got {type(value).__name__}")
        return value

    raise TypeError(f"{path}: unsupported type {tp!r}")


# -------------------------------------------------------------------------- schema


def schema_of(cls: type) -> dict[str, Any]:
    """Strict JSON schema: every field required, no additional properties.

    Only the LLM-safe subset is supported (see models.py header). Using dict or
    Optional in an LLM-facing dataclass raises TypeError on purpose.
    """
    return _schema(cls, cls.__name__)


def _schema(tp: Any, path: str) -> dict[str, Any]:
    origin = get_origin(tp)
    if dataclasses.is_dataclass(tp):
        hints = get_type_hints(tp)
        fields = [f for f in dataclasses.fields(tp) if f.init]
        return {
            "type": "object",
            "properties": {f.name: _schema(hints[f.name], f"{path}.{f.name}") for f in fields},
            "required": [f.name for f in fields],
            "additionalProperties": False,
        }
    if origin is list:
        (item_tp,) = get_args(tp)
        return {"type": "array", "items": _schema(item_tp, f"{path}[]")}
    if isinstance(tp, type) and issubclass(tp, Enum):
        return {"type": "string", "enum": [m.value for m in tp]}
    if origin is typing.Literal:
        return {"type": "string", "enum": list(get_args(tp))}
    simple = {str: "string", bool: "boolean", int: "integer", float: "number"}
    if tp in simple:
        return {"type": simple[tp]}
    raise TypeError(f"{path}: type {tp!r} is not allowed in LLM-facing models")


# ---------------------------------------------------------------------- extraction


def extract_json(text: str) -> Any:
    """Parse the first complete JSON object or array in ``text``.

    Handles ```json fences and leading/trailing prose. Raises ValidationError
    when nothing parseable is found.
    """
    text = text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    decoder = json.JSONDecoder()
    for i, ch in enumerate(text):
        if ch in "{[":
            try:
                obj, _ = decoder.raw_decode(text[i:])
                return obj
            except json.JSONDecodeError:
                continue
    raise ValidationError("no JSON object found in model output")


def to_jsonable(obj: Any) -> Any:
    """dataclass/enum -> plain JSON-serializable structure."""
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: to_jsonable(getattr(obj, f.name)) for f in dataclasses.fields(obj)}
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, list):
        return [to_jsonable(v) for v in obj]
    if isinstance(obj, dict):
        return {k: to_jsonable(v) for k, v in obj.items()}
    return obj
