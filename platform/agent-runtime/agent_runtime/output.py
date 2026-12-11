"""An agent's typed output: a dataclass the manifest names, written to the workspace as
`output.json` and held to its type before the session may complete.

    @dataclass(frozen=True)
    class Advisory:
        status: Literal["healthy", "attention"]
        findings: tuple[str, ...]

    output.write(ctx.workspace, Advisory("healthy", ()))

`agent.yaml` names the class (`output: db_admin.types:Advisory`). When a session reaches
completion the runtime reads `output.json` back and validates it against that class; a
missing or invalid file ends the session as an agent error, so nothing downstream reads an
output that is not what the agent declared.

The types are the standard library's, since the image carries no validation library: `str`,
`int`, `float`, `bool`, `None`, `Literal`, `list[T]`, `tuple[T, ...]`, `dict[str, T]`,
unions of these, and dataclasses built from them. Validation is strict: a bool is not an
int, an unknown key is refused, and nothing is converted. A refusal names the field and the
type it should have, never the value, which may hold what a tool read.
"""

from __future__ import annotations

import dataclasses
import importlib
import json
import math
import pathlib
import types
import typing
from typing import Any

OUTPUT_FILE = "output.json"
MAX_BYTES = 64 * 1024
MAX_DEPTH = 16


class OutputError(ValueError):
    """The value is not the declared output. The message names fields and types only."""


def _fields(cls: type) -> list[tuple[dataclasses.Field, Any]]:
    try:
        hints = typing.get_type_hints(cls)
    except Exception as exc:  # a name the annotations use and nothing defines
        raise OutputError(f"the field types of {cls.__name__} cannot be read") from exc
    return [(f, hints[f.name]) for f in dataclasses.fields(cls) if f.init]


def _name(hint: Any) -> str:
    if hint is None or hint is type(None):
        return "null"
    if isinstance(hint, type) and not typing.get_args(hint):
        return {
            "str": "text",
            "int": "a whole number",
            "float": "a number",
            "bool": "a boolean",
        }.get(hint.__name__, hint.__name__)
    return str(hint).replace("typing.", "")


def _is_union(hint: Any) -> bool:
    return typing.get_origin(hint) in (typing.Union, types.UnionType)


def supported(hint: Any, where: str = "output", depth: int = 0) -> None:
    """Raise OutputError unless values of `hint` can be validated and written as JSON."""
    if depth > MAX_DEPTH:
        raise OutputError(f"{where} is nested more than {MAX_DEPTH} deep")
    if hint in (str, int, float, bool, None, type(None)):
        return
    origin, args = typing.get_origin(hint), typing.get_args(hint)
    if origin is typing.Literal:
        if not args or not all(type(a) in (str, int, bool) for a in args):
            raise OutputError(f"{where}: a Literal may hold text, whole numbers and booleans")
        return
    if _is_union(hint):
        for arg in args:
            supported(arg, where, depth + 1)
        return
    if origin is list and len(args) == 1:
        return supported(args[0], f"{where}[]", depth + 1)
    if origin is tuple and len(args) == 2 and args[1] is Ellipsis:
        return supported(args[0], f"{where}[]", depth + 1)
    if origin is dict and len(args) == 2 and args[0] is str:
        return supported(args[1], f"{where}{{}}", depth + 1)
    if isinstance(hint, type) and dataclasses.is_dataclass(hint):
        for field, inner in _fields(hint):
            supported(inner, f"{where}.{field.name}", depth + 1)
        return
    raise OutputError(f"{where} has a type an output cannot hold ({_name(hint)})")


def validate(hint: Any, value: Any, where: str = "output") -> Any:
    """`value`, read from JSON, as an instance of `hint`; OutputError when it is not one."""
    if hint is None or hint is type(None):
        if value is not None:
            raise OutputError(f"{where} must be null")
        return None
    if hint is bool or hint is str:
        if type(value) is not hint:
            raise OutputError(f"{where} must be {_name(hint)}")
        return value
    if hint is int:
        if type(value) is not int:
            raise OutputError(f"{where} must be a whole number")
        return value
    if hint is float:
        if type(value) not in (int, float) or not math.isfinite(value):
            raise OutputError(f"{where} must be a finite number")
        return float(value)
    origin, args = typing.get_origin(hint), typing.get_args(hint)
    if origin is typing.Literal:
        if not any(type(value) is type(a) and value == a for a in args):
            raise OutputError(f"{where} must be one of the values its type lists")
        return value
    if _is_union(hint):
        for arg in args:
            try:
                return validate(arg, value, where)
            except OutputError:
                continue
        raise OutputError(f"{where} must be {' or '.join(_name(a) for a in args)}")
    if origin in (list, tuple):
        if type(value) not in (list, tuple):
            raise OutputError(f"{where} must be a list")
        items = [validate(args[0], item, f"{where}[{i}]") for i, item in enumerate(value)]
        return items if origin is list else tuple(items)
    if origin is dict:
        if type(value) is not dict or not all(type(k) is str for k in value):
            raise OutputError(f"{where} must be a mapping with text keys")
        return {k: validate(args[1], v, f"{where}{{}}") for k, v in value.items()}
    if isinstance(hint, type) and dataclasses.is_dataclass(hint):
        if type(value) is not dict:
            raise OutputError(f"{where} must be a mapping")
        fields = _fields(hint)
        known = {f.name for f, _ in fields}
        if not all(type(k) is str and k in known for k in value):
            raise OutputError(f"{where} has a key that is not a field of {hint.__name__}")
        built = {}
        for field, inner in fields:
            if field.name in value:
                built[field.name] = validate(inner, value[field.name], f"{where}.{field.name}")
            elif (
                field.default is dataclasses.MISSING
                and field.default_factory is dataclasses.MISSING
            ):
                raise OutputError(f"{where}.{field.name} is missing")
        try:
            return hint(**built)
        except OutputError:
            raise
        except Exception as exc:  # the class's own checks; its text is not kept
            raise OutputError(f"{where} was refused by {hint.__name__}") from exc
    raise OutputError(f"{where} has a type an output cannot hold")


def plain(value: Any) -> Any:
    """A validated output as JSON holds it: dataclasses as mappings, tuples as lists."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: plain(getattr(value, f.name)) for f in dataclasses.fields(value) if f.init}
    if isinstance(value, list | tuple):
        return [plain(item) for item in value]
    if isinstance(value, dict):
        return {key: plain(item) for key, item in value.items()}
    return value


def json_schema(hint: Any) -> dict[str, Any]:
    """The JSON Schema of an output type, for a caller that reads `output.json`."""
    supported(hint)
    if hint is None or hint is type(None):
        return {"type": "null"}
    if hint in (str, int, float, bool):
        return {"type": {str: "string", int: "integer", float: "number", bool: "boolean"}[hint]}
    origin, args = typing.get_origin(hint), typing.get_args(hint)
    if origin is typing.Literal:
        return {"enum": list(args)}
    if _is_union(hint):
        return {"anyOf": [json_schema(arg) for arg in args]}
    if origin in (list, tuple):
        return {"type": "array", "items": json_schema(args[0])}
    if origin is dict:
        return {"type": "object", "additionalProperties": json_schema(args[1])}
    fields = _fields(hint)
    return {
        "type": "object",
        "title": hint.__name__,
        "properties": {f.name: json_schema(inner) for f, inner in fields},
        "required": [
            f.name
            for f, _ in fields
            if f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING
        ],
        "additionalProperties": False,
    }


def resolve(reference: str) -> type:
    """The dataclass a manifest's `output: module:Class` names."""
    module, _, name = reference.partition(":")
    try:
        cls = getattr(importlib.import_module(module), name)
    except Exception as exc:  # whatever importing the agent's module raised
        raise OutputError(f"the output type {reference} cannot be imported") from exc
    if not isinstance(cls, type) or not dataclasses.is_dataclass(cls):
        raise OutputError(f"the output type {reference} is not a dataclass")
    supported(cls)
    return cls


def write(workspace: pathlib.Path | str, value: Any) -> dict[str, str]:
    """Write an output to the workspace, held to its own type first, so a tool learns of
    a wrong value where it built it. Returns `{"path": "output.json"}`."""
    cls = type(value)
    if not dataclasses.is_dataclass(cls):
        raise OutputError("an output is an instance of a dataclass")
    supported(cls)
    document = plain(value)
    validate(cls, document)
    try:
        data = json.dumps(document, allow_nan=False, sort_keys=True)
    except ValueError as exc:
        raise OutputError("the output holds a number JSON cannot write") from exc
    if len(data.encode()) > MAX_BYTES:
        raise OutputError(f"the output is over {MAX_BYTES} bytes as JSON")
    path = pathlib.Path(workspace) / OUTPUT_FILE
    if path.is_symlink():  # a restored workspace may hold one; never write through it
        path.unlink()
    path.write_text(data + "\n", encoding="utf-8")
    return {"path": OUTPUT_FILE}


def read(workspace: pathlib.Path | str, cls: type) -> Any:
    """The workspace's output as an instance of `cls`; OutputError when there is none or it
    is not one."""
    path = pathlib.Path(workspace) / OUTPUT_FILE
    if path.is_symlink() or not path.is_file():
        raise OutputError(f"{OUTPUT_FILE} was not written")
    if path.stat().st_size > MAX_BYTES:
        raise OutputError(f"{OUTPUT_FILE} is over {MAX_BYTES} bytes")
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise OutputError(f"{OUTPUT_FILE} is not JSON") from exc
    return validate(cls, document)


def completion_problem(workspace: pathlib.Path | str, reference: str) -> str | None:
    """Why a session whose manifest declares `reference` may not complete; None when its
    output is there and valid."""
    try:
        read(workspace, resolve(reference))
    except OutputError as exc:
        return str(exc)
    return None
