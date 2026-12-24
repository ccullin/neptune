"""Decode Turbo Stream 2.x Single Fetch data without executing JavaScript.

JS types without faithful Python equivalents stay as inert value objects. A
reference to the same table slot returns the same object, including cycles.
"""

import json
import math
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from .exceptions import DecodeError

MAX_BYTES = 2 * 1024 * 1024
MAX_SLOTS = 100_000


class Special(Enum):
    HOLE = "hole"
    UNDEFINED = "undefined"


@dataclass(eq=False)
class TaggedValue:
    tag: str
    values: list[Any] = field(default_factory=list)


@dataclass(eq=False)
class DeferredValue:
    settled: bool = False
    rejected: bool = False
    value: Any = Special.UNDEFINED


class NullObject(dict[str, Any]):
    """A JS null-prototype object (with normal Python dict operations)."""


_SENTINELS = {
    -2: math.nan, -3: -math.inf, -4: -0.0, -5: None,
    -6: math.inf, -7: Special.UNDEFINED,
}
_REMIX_TAGS = {
    "SanitizedError": 3, "ErrorResponse": 3, "SingleFetchRedirect": 1,
    "SingleFetchClassInstance": 1, "SingleFetchFallback": 0,
}
_KEY = re.compile(r"_(0|[1-9][0-9]*)\Z")
_FRAME = re.compile(r"([PE])(0|[1-9][0-9]*):(.*)\Z")


def _invalid() -> DecodeError:
    return DecodeError("Invalid or unsupported Turbo Stream 2.x response.")


def _json(line: str) -> Any:
    def invalid_constant(_: str) -> Any:
        raise _invalid()

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        result = dict(items)
        if len(result) != len(items):
            raise _invalid()
        return result

    return json.loads(line, parse_constant=invalid_constant, object_pairs_hook=pairs)


class _Table:
    def __init__(self) -> None:
        self.raw: list[Any] = []
        self.values: dict[int, Any] = {}
        self.deferred: dict[int, DeferredValue] = {}

    def append(self, frame: Any) -> Any:
        if type(frame) is int and frame in _SENTINELS:
            return _SENTINELS[frame]
        if not isinstance(frame, list) or not frame or len(self.raw) + len(frame) > MAX_SLOTS:
            raise _invalid()
        start = len(self.raw)
        self.raw.extend(frame)
        return self.ref(start)

    def ref(self, index: Any, depth: int = 0) -> Any:
        if type(index) is not int:
            raise _invalid()
        if index in _SENTINELS:
            return _SENTINELS[index]
        if not 0 <= index < len(self.raw) or depth > 200:
            raise _invalid()
        if index in self.values:
            return self.values[index]

        value = self.raw[index]
        if isinstance(value, dict):
            return self.object(index, value, {}, depth)
        if isinstance(value, list):
            if value and isinstance(value[0], str):
                return self.tag(index, value[0], value[1:], depth)
            array: list[Any] = []
            self.values[index] = array
            array.extend(Special.HOLE if type(i) is int and i == -1 else self.ref(i, depth + 1)
                         for i in value)
            return array
        if type(value) not in (str, int, float, bool) or (
            isinstance(value, float) and not math.isfinite(value)
        ):
            raise _invalid()
        self.values[index] = value  # A number in a table slot is a literal, not a reference.
        return value

    def object(self, index: int, value: dict[str, Any], result: dict[str, Any], depth: int) -> Any:
        self.values[index] = result
        for encoded_key, ref in value.items():
            match = _KEY.fullmatch(encoded_key)
            if not match:
                raise _invalid()
            key = self.ref(int(match[1]), depth + 1)
            if not isinstance(key, str) or key in result:
                raise _invalid()
            result[key] = self.ref(ref, depth + 1)
        return result

    def tag(self, index: int, tag: str, args: list[Any], depth: int) -> Any:
        if tag == "N" and len(args) == 1 and isinstance(args[0], dict):
            return self.object(index, args[0], NullObject(), depth)
        if tag == "P" and len(args) == 1 and type(args[0]) is int and args[0] == index:
            value = self.deferred.setdefault(index, DeferredValue())
        elif tag == "Z" and len(args) == 1 and type(args[0]) is int and 0 <= args[0] < index:
            value = self.ref(args[0], depth + 1)
        elif tag == "B" and len(args) == 1 and isinstance(args[0], str) and re.fullmatch(r"-?[0-9]+", args[0]):
            value = int(args[0])
        elif tag in ("S", "M") or tag in _REMIX_TAGS:
            if (tag == "M" and len(args) % 2) or (tag in _REMIX_TAGS and len(args) != _REMIX_TAGS[tag]):
                raise _invalid()
            value = TaggedValue(tag)
            self.values[index] = value
            resolved = [self.ref(i, depth + 1) for i in args]
            value.values.extend(zip(resolved[::2], resolved[1::2]) if tag == "M" else resolved)
        elif (tag == "D" and len(args) == 1 and (args[0] is None or type(args[0]) is int)) or (
            ((tag in ("U", "Y") and len(args) == 1) or (tag == "R" and len(args) == 2)
             or (tag == "E" and len(args) in (1, 2))) and all(isinstance(v, str) for v in args)
        ):
            value = TaggedValue(tag, args)
        else:
            raise _invalid()
        self.values[index] = value
        return value


def decode(body: bytes | str) -> Any:
    """Read a complete, bounded Turbo Stream 2.x response (including deferred frames)."""
    if len(body) > MAX_BYTES:
        raise DecodeError("Turbo Stream response exceeds the size limit.")
    try:
        if isinstance(body, bytes):
            body = body.decode("utf-8-sig")
        elif len(body.encode("utf-8")) > MAX_BYTES:
            raise DecodeError("Turbo Stream response exceeds the size limit.")
        first, *frames = body.split("\n")
        table = _Table()
        result = table.append(_json(first))
        for line in frames:
            if not line.strip():
                continue
            frame = _FRAME.fullmatch(line.rstrip("\r"))
            if not frame:
                raise _invalid()
            pending = table.deferred.get(int(frame[2]))
            if pending is None or pending.settled:
                raise _invalid()
            pending.value = table.append(_json(frame[3]))
            pending.rejected = frame[1] == "E"
            pending.settled = True
        if not all(item.settled for item in table.deferred.values()):
            raise DecodeError("Turbo Stream ended before a deferred value settled.")
        return result
    except (ValueError, RecursionError):
        raise _invalid() from None
