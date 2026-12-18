# SPDX-FileCopyrightText: 2026 The OATS Authors
# SPDX-License-Identifier: Apache-2.0

import sys
from collections.abc import Callable, Iterator
from enum import Enum
from typing import Any

_PATH_PART_LIMIT = 100
_MESSAGE_LIMIT = 1000
_JSON_TYPES = "dict, list, str, int, float, bool or None"
_SCALARS = frozenset({str, int, float, bool, type(None)})
_STR = frozenset({str})
_ENUM_VALUES = (str, int, float)
_CONVERT = "convert the record with oatschema.to_json_data(record), which keeps every value exactly"


def shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else f"{text[: limit - 1]}…"


def format_path(path: tuple[str | int, ...]) -> str:
    """Return ``path`` as short, printable text."""
    location = shorten("/".join(shorten(str(part), _PATH_PART_LIMIT) for part in path), _MESSAGE_LIMIT)
    return location.encode("utf-8", "backslashreplace").decode("utf-8")


def type_name(value: Any) -> str:
    """Return the qualified name of ``value``'s type, such as ``numpy.float32``."""
    return qualified_name(type(value))


def qualified_name(kind: type) -> str:
    """Return the qualified name of ``kind``, such as ``numpy.float32``."""
    module = getattr(kind, "__module__", "builtins")
    name = kind.__qualname__ if module == "builtins" else f"{module}.{kind.__qualname__}"
    return shorten(name, _PATH_PART_LIMIT)


class NoJSONForm(Exception):
    """A value or property name with no exact JSON form, and why, if the type alone doesn't say."""

    def __init__(self, reason: str = "which has no exact JSON form") -> None:
        super().__init__(reason)
        self.reason = reason


class NotJSONType(Exception):
    """A value or property name with an exact JSON form, whose type is not a JSON type."""


def _described(value: Any) -> str:
    numpy = sys.modules.get("numpy")
    if numpy is not None and isinstance(value, numpy.ndarray):
        return f"{type_name(value)} of dtype {shorten(str(value.dtype), _PATH_PART_LIMIT)}"
    return type_name(value)


def no_json_form(path: tuple[str | int, ...], value: Any, error: NoJSONForm | None = None) -> TypeError:
    reason = NoJSONForm().reason if error is None else error.reason
    return TypeError(
        f"the value at /{format_path(path)} has type {_described(value)}, {reason}; "
        f"a record must be JSON data ({_JSON_TYPES})"
    )


def not_json_type(path: tuple[str | int, ...], value: Any) -> TypeError:
    return TypeError(f"the value at /{format_path(path)} has type {_described(value)}, not a JSON type; {_CONVERT}")


def bad_key(path: tuple[str | int, ...], key: Any, error: Exception) -> TypeError:
    where = f"a property name in the object at /{format_path(path)} has type {type_name(key)}"
    if isinstance(error, NoJSONForm):
        return TypeError(f"{where}, {error.reason}; property names must be str")
    return TypeError(f"{where}, not str; {_CONVERT}")


def contains_itself(path: tuple[str | int, ...], value: Any) -> TypeError:
    return TypeError(
        f"the value at /{format_path(path)} has type {type_name(value)} and contains itself, so it has no JSON form"
    )


def duplicate_keys(path: tuple[str | int, ...], value: Any) -> TypeError:
    return TypeError(
        f"two property names in the object at /{format_path(path)}, of type {type_name(value)}, "
        "are the same str once converted"
    )


def _enum_value(value: Enum) -> Any:
    member_type = getattr(type(value), "_member_type_", object)
    if member_type is object:
        raise NoJSONForm
    if member_type not in _ENUM_VALUES:
        raise NoJSONForm(f"an enum member whose base type {qualified_name(member_type)} isn't str, int or float")
    inner: Any = value
    seen = set()
    while isinstance(inner, Enum):
        if inner is not value and issubclass(type(inner), (dict, list)):
            raise NoJSONForm(
                "an enum member whose value is an enum member built on a dict or list, so it has no single JSON form"
            )
        seen.add(id(inner))
        inner = inner.value
        if id(inner) in seen:
            raise NoJSONForm("an enum member whose value leads back to itself, so it has no JSON form")
    base = member_type
    if type(inner) is base:
        if _same_plain(base, inner, value):
            return inner
        raise NoJSONForm(
            f"an enum member whose value differs from the {base.__name__} it is, so it has no single JSON form"
        )
    raise NoJSONForm(
        f"an enum member that is a {base.__name__} but whose value is of type {type(inner).__name__}, "
        "so it has no single JSON form"
    )


def _same_plain(base: type, value: Any, member: Any) -> bool:
    if base is float:
        return float.__repr__(value) == float.__repr__(float.__float__(member))
    if base is int:
        return bool(value == int.__int__(member))
    return bool(value == str.__str__(member))


def _refuse(value: Any) -> Any:
    raise NoJSONForm


def _array(value: Any) -> Any:
    numpy = sys.modules["numpy"]
    dtype = value.dtype
    kind = dtype.kind
    if kind == "T" and hasattr(dtype, "na_object") and type(dtype.na_object) not in _SCALARS:
        raise NoJSONForm(f"whose missing-value marker has type {type_name(dtype.na_object)}, not a JSON type")
    if kind in "biuUT" or (kind == "f" and dtype.itemsize <= 8):
        if dtype.type is numpy.longdouble:
            value = numpy.ndarray.astype(value, numpy.float64, subok=False)
        return numpy.ndarray.tolist(value)
    raise NoJSONForm


def _double(value: Any) -> float:
    return float(sys.modules["numpy"].longdouble.__float__(value))


def _numpy_converter(kind: type, numpy: Any) -> Callable[[Any], Any]:
    if issubclass(kind, numpy.ndarray):
        return _refuse if issubclass(kind, numpy.ma.MaskedArray) else _array
    if issubclass(kind, (numpy.datetime64, numpy.timedelta64)):
        return _refuse
    if issubclass(kind, numpy.floating) and numpy.dtype(kind).itemsize <= 8:
        return _double if issubclass(kind, numpy.longdouble) else numpy.generic.item
    if issubclass(kind, (numpy.bool_, numpy.integer, numpy.str_)):
        return numpy.generic.item  # type: ignore[no-any-return]
    return _refuse


def _converter(kind: type) -> Callable[[Any], Any]:
    if issubclass(kind, Enum):
        return _enum_value
    numpy = sys.modules.get("numpy")
    if numpy is not None and issubclass(kind, (numpy.generic, numpy.ndarray)):
        return _numpy_converter(kind, numpy)
    if issubclass(kind, str):
        return str.__str__
    if issubclass(kind, int):
        return int.__int__
    if issubclass(kind, float):
        return float.__float__
    return _refuse


_CONVERTERS: dict[type, Callable[[Any], Any]] = {}
_CONVERTERS_LIMIT = 1024


def convert_value(value: Any) -> Any:
    """Return the plain JSON form of a value that is not a dict, list or tuple, keeping it exactly.

    A numpy array becomes a list of plain values. Raises ``NoJSONForm`` if the value has no exact JSON form.
    """
    kind = type(value)
    if kind in _SCALARS:
        return value
    converter = _CONVERTERS.get(kind)
    if converter is None:
        converter = _converter(kind)
        if len(_CONVERTERS) >= _CONVERTERS_LIMIT:
            _CONVERTERS.clear()
        _CONVERTERS[kind] = converter
    return converter(value)


def accepted_value(value: Any) -> Any:
    """Return what the validators read for a value that is not a dict, list or tuple.

    That is the value itself if it is a JSON scalar, or an enum member that ``to_json_data`` converts.
    Raises ``NotJSONType`` if it has an exact JSON form that ``to_json_data`` would give it,
    and ``NoJSONForm`` if it has none.
    """
    if type(value) in _SCALARS:
        return value
    if not isinstance(value, Enum) and isinstance(value, tuple):
        raise NotJSONType
    converted = convert_value(value)
    if isinstance(value, Enum):
        return converted
    raise NotJSONType


def convert_key(key: Any) -> str:
    """Return the plain str form of a property name. Raises ``NoJSONForm`` if it is not a str."""
    if type(key) is str:
        return key
    if isinstance(key, Enum):
        value = _enum_value(key)
        if type(value) is str:
            return value
        raise NoJSONForm
    if isinstance(key, str):
        return str.__str__(key)
    raise NoJSONForm


def accepted_key(key: Any) -> str:
    """Return what the validators read for a property name: a str, or a str enum member's value.

    Raises ``NotJSONType`` for another subclass of str, and ``NoJSONForm`` for anything else.
    """
    converted = convert_key(key)
    if type(key) is str or isinstance(key, Enum):
        return converted
    raise NotJSONType


def mapping_items(value: dict[Any, Any]) -> Any:
    """Return the items of a dict in its own iteration order, the order ``json.dumps`` uses, as a sized collection."""
    return dict.items(value) if type(value) is dict else list(value.items())


def _is_container(value: Any) -> bool:
    return not isinstance(value, Enum) and isinstance(value, (dict, list, tuple))


def _is_accepted_container(value: Any) -> bool:
    return type(value) is tuple or (not isinstance(value, Enum) and isinstance(value, (dict, list)))


class _Frame:
    __slots__ = ("entries", "is_object", "parent", "result", "size", "slot", "source")

    def __init__(self, source: Any, parent: "_Frame | None", slot: Any, *, raw: bool) -> None:
        self.source = source
        self.parent = parent
        self.slot = slot
        self.is_object = isinstance(source, dict)
        self.result: Any = {} if self.is_object else []
        self.entries: Iterator[tuple[Any, Any]]
        self.size = 0
        if self.is_object:
            items = dict.items(source) if raw else mapping_items(source)
            self.size = len(items)
            self.entries = iter(items)
        elif type(source) is list or (raw and isinstance(source, list)):
            self.entries = enumerate(list.__iter__(source))
        elif type(source) is tuple or raw:
            self.entries = enumerate(tuple.__iter__(source))
        else:
            self.entries = enumerate(source)

    def path(self) -> tuple[str | int, ...]:
        slots: list[Any] = []
        frame: _Frame | None = self
        while frame is not None and frame.parent is not None:
            slots.append(frame.slot)
            frame = frame.parent
        return tuple(reversed(slots))


def _copy_flat(value: Any) -> Any:
    kind = type(value)
    if kind is dict:
        if _STR.issuperset(map(type, value)) and _SCALARS.issuperset(map(type, value.values())):
            return dict(value)
    elif kind is list or kind is tuple:
        if _SCALARS.issuperset(map(type, value)):
            return list(value)
    return None


def _walk(record: Any, value_of: Callable[[Any], Any], key_of: Callable[[Any], str], *, strict: bool) -> Any:
    is_container = _is_accepted_container if strict else _is_container
    if not is_container(record):
        try:
            return value_of(record)
        except NotJSONType:
            raise not_json_type((), record) from None
        except NoJSONForm as error:
            raise no_json_form((), record, error) from None
    flat = _copy_flat(record)
    if flat is not None:
        return flat
    root = _Frame(record, None, None, raw=strict)
    frames = [root]
    open_containers = {id(record)}
    while frames:
        frame = frames[-1]
        result = frame.result
        for slot, item in frame.entries:
            if frame.is_object:
                if type(slot) is not str:
                    try:
                        slot = key_of(slot)
                    except (NotJSONType, NoJSONForm) as error:
                        raise bad_key(frame.path(), slot, error) from None
            kind = type(item)
            if kind in _SCALARS:
                value = item
            elif kind is dict or kind is list or is_container(item):
                flat = _copy_flat(item)
                if flat is None:
                    if id(item) in open_containers:
                        raise contains_itself((*frame.path(), slot), item)
                    child = _Frame(item, frame, slot, raw=strict)
                    value = child.result
                    frames.append(child)
                    open_containers.add(id(item))
                else:
                    value = flat
            else:
                try:
                    value = value_of(item)
                except NotJSONType:
                    raise not_json_type((*frame.path(), slot), item) from None
                except NoJSONForm as error:
                    raise no_json_form((*frame.path(), slot), item, error) from None
            if frame.is_object:
                result[slot] = value
            else:
                result.append(value)
            if frames[-1] is not frame:
                break
        else:
            frames.pop()
            open_containers.discard(id(frame.source))
            if frame.is_object and len(result) != frame.size:
                raise duplicate_keys(frame.path(), frame.source)
    return root.result


def to_json_data(record: Any) -> Any:
    """Return a copy of ``record`` as plain JSON data: dict, list, str, int, float, bool and None.

    Every value keeps its exact value, and ``record`` is not modified. These are converted:

    - numpy bool, integer and floating scalars and 0-d arrays, to ``bool``, ``int`` and ``float``,
      so a float32 becomes the float with the same value (``0.10000000149011612`` for ``float32(0.1)``);
    - numpy ``str_``, to ``str``;
    - numpy bool, integer, floating and str arrays (dtype ``U``, and ``StringDType``), to lists;
    - subclasses of ``str``, ``int`` and ``float``, such as ``IntEnum`` and ``StrEnum`` members, to their plain value
      (an enum member only if its base type is exactly ``str``, ``int`` or ``float`` and its value is its own
      plain value; if its value is another enum member, the end of that chain is compared instead, unless a member
      on the way is built on a ``dict`` or ``list``);
    - tuples, and subclasses of ``dict``, ``list`` and ``tuple``, to dicts and lists, keeping each one's own order,
      as ``json.dumps`` reads it;
    - property names whose type is a subclass of ``str``, such as numpy ``str_``, to ``str``.

    Nothing changes type otherwise, and nothing is rounded. NaN and infinities are floats, so they stay as they are:
    ``check_numbers`` deals with them. numpy is not needed.

    Raises:
        TypeError: a value or property name has no exact JSON form, such as a ``Decimal``, a ``datetime``,
            a ``set``, ``bytes``, a numpy ``longdouble`` wider than a ``float``, a ``datetime64``, a masked or
            object array, an enum member that isn't converted as above, an int property name, or a value
            that contains itself. The message gives its path and type.
    """
    return _walk(record, convert_value, convert_key, strict=False)


def check_json_data(record: Any) -> None:
    """Raise ``TypeError`` unless every value in ``record`` is one the validators read as JSON data.

    The message gives the path and type of the first value that isn't, and says to call ``to_json_data``
    if that value has an exact JSON form.
    """
    _walk(record, accepted_value, accepted_key, strict=True)
