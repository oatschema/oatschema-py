# SPDX-FileCopyrightText: 2026 The OATS Authors
# SPDX-License-Identifier: Apache-2.0

import copyreg
import hashlib
import math
import pickle
import re
import sys
from collections.abc import Iterator
from enum import Enum
from functools import lru_cache
from itertools import chain
from typing import TYPE_CHECKING, Any

from oatschema._json import check_json_data, format_path, shorten
from oatschema._schemas import SchemaName, check_arguments, get_schema, resolve

if TYPE_CHECKING:
    import jsonschema_rs

_MASK = "…"
_MESSAGE_LIMIT = 1000
_VALIDATOR_CALL = "{}(name, version=None, *, check_formats=True)"
_RECORD_CALL = "{}(record, name, version=None, *, check_formats=True)"
_DATE_TIME = re.compile(
    r"([0-9]{4})-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])[Tt]([01][0-9]|2[0-3]):([0-5][0-9]):([0-5][0-9]|60)"
    r"(?:\.[0-9]+)?(?:[Zz]|([+-])([01][0-9]|2[0-3]):([0-5][0-9]))"
)
_DAYS_IN_MONTH = (31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
_ENCODED_SURROGATE = re.compile(rb"\xed[\xa0-\xbf][\x80-\xbf]")
_SCALAR_TYPES = frozenset({float, int, bool, type(None)})
_MAX_SCAN_DEPTH = 2048
_PICKLE_DEPTH_FOLLOWS_RECURSION_LIMIT = sys.version_info < (3, 12)
_PICKLE_SAFE_RECURSION_LIMIT = 5000
_SURROGATE_MESSAGE = "… contains an unpaired surrogate, which RFC 7493 does not allow in JSON text"
_TOO_DEEP = "Recursion limit reached"
STAND_IN_DEPTH = 64
_CONTAINERS = (dict, list, tuple)
_READER = {"items": {"$ref": "#"}, "additionalProperties": {"$ref": "#"}}


class ValidationError(ValueError):
    """A record that does not conform to its schema.

    ``path`` locates the failing value within the record, ``schema_path`` the schema location that rejected it,
    and ``keyword`` the JSON Schema keyword at the end of ``schema_path`` (``"maxLength"``, ``"required"``, …).

    ``message`` shows each value from the record as ``…``, quoting only property names, and is at most about 1 KB.
    ``str()`` also shortens long parts of ``path``. The underlying validator's error is not kept.
    ``schema_path`` and ``keyword`` are empty for a check no schema keyword expresses, such as an unpaired surrogate.
    """

    __module__ = "oatschema"

    def __init__(
        self,
        message: str,
        *,
        schema_name: str,
        schema_version: str,
        path: tuple[str | int, ...] = (),
        schema_path: tuple[str | int, ...] = (),
    ) -> None:
        super().__init__(message)
        self.message = message
        self.schema_name = schema_name
        self.schema_version = schema_version
        self.path = path
        self.schema_path = schema_path
        self.keyword = next((part for part in reversed(schema_path) if isinstance(part, str)), "")

    def __str__(self) -> str:
        return f"{self.schema_name} {self.schema_version} at /{format_path(self.path)}: {self.message}"

    def __reduce__(self) -> tuple[Any, ...]:
        return copyreg.__newobj__, (type(self), *self.args), vars(self)  # type: ignore[attr-defined]


def _is_date_time(value: str) -> bool:
    match = _DATE_TIME.fullmatch(value)
    if match is None:
        return False
    year, month, day, hour, minute, second, sign, offset_hour, offset_minute = match.groups()
    if day > "28":
        days = _DAYS_IN_MONTH[int(month) - 1]
        number = int(year)
        if month == "02" and number % 4 == 0 and (number % 100 != 0 or number % 400 == 0):
            days += 1
        if int(day) > days:
            return False
    if second == "60":
        direction = -1 if sign == "-" else 1
        offset = int(offset_hour or 0) * 60 + int(offset_minute or 0)
        return (int(hour) * 60 + int(minute) - direction * offset) % 1440 == 1439
    return True


def _well_formed(text: str) -> bool:
    return text.isascii() or not any("\ud800" <= character <= "\udfff" for character in text)


def _surrogates(record: Any) -> Iterator[tuple[str | int, ...]]:
    stack: list[tuple[Any, tuple[str | int, ...]]] = [(record, ())]
    while stack:
        value, path = stack.pop()
        if len(path) > _MAX_SCAN_DEPTH:
            continue
        if isinstance(value, Enum) and not isinstance(value, str):
            value = value.value
        if isinstance(value, str):
            if not _well_formed(value):
                yield path
        elif isinstance(value, dict):
            for key, item in reversed(dict.items(value)):
                if isinstance(key, str) and not _well_formed(key):
                    yield (*path, key)
                stack.append((item, (*path, key)))
        elif isinstance(value, (list, tuple)):
            items = list(list.__iter__(value) if isinstance(value, list) else tuple.__iter__(value))
            if not _SCALAR_TYPES.issuperset(map(type, items)):
                stack.extend(((items[index], (*path, index)) for index in range(len(items) - 1, -1, -1)))


class _PlainPickler(pickle.Pickler):
    def reducer_override(self, obj: Any) -> Any:
        raise ValueError


class _SurrogateScan:
    __slots__ = ("found", "tail")

    def __init__(self) -> None:
        self.found = False
        self.tail = b""

    def write(self, data: Any) -> None:
        if self.found:
            return
        if self.tail:
            data = self.tail + data
        self.found = _ENCODED_SURROGATE.search(data) is not None
        self.tail = bytes(data[-2:])


_PICKLERS: list[tuple[_SurrogateScan, _PlainPickler]] = []


def _scanned(record: Any) -> bool | None:
    """Pickle ``record``, keeping nothing, if it holds only exact built-in types and no cycle.

    Returns whether the pickle may hold an unpaired surrogate, or ``None`` if ``record`` holds something else
    (a subclass, an enum, a ``Decimal``, a cycle) or is too deep to pickle. Before Python 3.12, pickle nests as deep
    as the recursion limit allows, so above a limit that every default thread stack can hold, it isn't tried.
    """
    if _PICKLE_DEPTH_FOLLOWS_RECURSION_LIMIT and sys.getrecursionlimit() > _PICKLE_SAFE_RECURSION_LIMIT:
        return None
    try:
        scan, pickler = _PICKLERS.pop()
    except IndexError:
        scan = _SurrogateScan()
        pickler = _PlainPickler(scan, pickle.HIGHEST_PROTOCOL)
        pickler.fast = True
    else:
        scan.found = False
        scan.tail = b""
    try:
        pickler.dump(record)
    except Exception:
        return None
    _PICKLERS.append((scan, pickler))
    return scan.found


def _surrogate_paths(record: Any, scanned: bool | None) -> Iterator[tuple[str | int, ...]]:
    if scanned is False:
        return iter(())
    return _surrogates(record)


_NOT_JSON = "the record must be JSON data (dict, list, str, int, float, bool or None)"


def _resolved(value: Any) -> Any:
    seen = set()
    while isinstance(value, Enum):
        seen.add(id(value))
        value = value.value
        if id(value) in seen:
            raise TypeError(f"{_NOT_JSON}: an Enum value resolves to itself")
    return value


def _is_container(value: Any) -> bool:
    return isinstance(value, (dict, list)) or type(value) is tuple


def _decimal_text(negative: bool, digits: str, exponent: int) -> bytes:
    significant = digits.lstrip("0")
    trimmed = significant.rstrip("0")
    if not trimmed:
        return b"n0"
    exponent += len(significant) - len(trimmed)
    return f"n{'-' if negative else ''}{trimmed}e{exponent}".encode()


@lru_cache(maxsize=1)
def _whole_floats_compare_exactly() -> bool:
    return not _jsonschema_rs().validator_for({"const": 1e23}).is_valid(10**23)


def _number_text(value: Any) -> bytes | None:
    kind = type(value)
    if kind is int:
        try:
            digits = str(abs(value))
        except ValueError:
            return None
        return _decimal_text(value < 0, digits, 0)
    if kind is float:
        if not math.isfinite(value):
            return None
        if value.is_integer() and _whole_floats_compare_exactly():
            return _decimal_text(value < 0, str(abs(int(value))), 0)
        mantissa, _, power = repr(value).partition("e")
        whole, _, fraction = mantissa.partition(".")
        return _decimal_text(whole.startswith("-"), whole.lstrip("-") + fraction, int(power or 0) - len(fraction))
    raise TypeError(_NOT_JSON)


def _scalar_digest(value: Any) -> bytes:
    kind = type(value)
    if value is None:
        text = b"null"
    elif kind is bool:
        text = b"true" if value else b"false"
    elif kind is str:
        text = b"s" + value.encode("utf-8", "surrogatepass")
    else:
        number = _number_text(value)
        text = f"u{id(value)}".encode() if number is None else number
    return hashlib.sha256(text).digest()


def _key(key: Any) -> str:
    if type(key) is str:
        return key
    if isinstance(key, Enum) and isinstance(key, str):
        return str.__str__(key)
    raise TypeError(f"{_NOT_JSON}: a property name is not a str")


def _raw_items(value: list[Any] | tuple[Any, ...]) -> list[Any] | tuple[Any, ...]:
    if type(value) is list or type(value) is tuple:
        return value
    return list(list.__iter__(value) if isinstance(value, list) else tuple.__iter__(value))


def _container_digest(value: Any, digests: dict[int, bytes]) -> bytes:
    def child(item: Any) -> bytes:
        item = _resolved(item)
        return digests[id(item)] if _is_container(item) else _scalar_digest(item)

    if isinstance(value, dict):
        entries = sorted((_key(key), item) for key, item in dict.items(value))
        digest = hashlib.sha256(b"{")
        for key, item in entries:
            encoded = key.encode("utf-8", "surrogatepass")
            digest.update(len(encoded).to_bytes(8, "big") + encoded + child(item))
    else:
        digest = hashlib.sha256(b"[")
        for item in _raw_items(value):
            digest.update(child(item))
    return digest.digest()


def _stand_in(value: Any) -> str:
    value = _resolved(value)
    if not _is_container(value):
        return _MASK + _scalar_digest(value).hex()
    digests: dict[int, bytes] = {}
    open_containers: set[int] = set()
    stack: list[tuple[Any, bool]] = [(value, False)]
    while stack:
        node, finished = stack.pop()
        ident = id(node)
        if finished:
            open_containers.discard(ident)
            digests[ident] = _container_digest(node, digests)
        elif ident not in digests:
            if ident in open_containers:
                raise TypeError(f"{_NOT_JSON}: it contains itself")
            open_containers.add(ident)
            stack.append((node, True))
            children = dict.values(node) if isinstance(node, dict) else _raw_items(node)
            stack.extend((item, False) for item in map(_resolved, children) if _is_container(item))
    return _MASK + digests[id(value)].hex()


def stand_in_deep_values(value: Any, *, depth: int = 0) -> Any:
    """Return ``value`` with every value ``STAND_IN_DEPTH`` levels down replaced by a str.

    Two replaced values get the same str when jsonschema-rs finds them equal, and otherwise differ unless SHA-256
    collides, so ``const``, ``enum`` and ``uniqueItems`` decide as they would on ``value``. Ints compare
    by exact value, and a float by its ``repr``, except that a whole float compares by its exact value where the
    installed jsonschema-rs does so (0.61 and later); NaN, infinities and ints too long for decimal text equal only the
    same object.
    Unchanged containers are shared with ``value``.
    """
    if depth == STAND_IN_DEPTH:
        return _stand_in(value)
    resolved = _resolved(value)
    if isinstance(resolved, dict):
        changed = {}
        for key, item in dict.items(resolved):
            new = stand_in_deep_values(item, depth=depth + 1)
            if new is not item:
                changed[key] = new
        if not changed:
            return resolved
        copied = dict(dict.items(resolved))
        copied.update(changed)
        return copied
    if isinstance(resolved, list) or type(resolved) is tuple:
        raw = _raw_items(resolved)
        if depth + 1 < STAND_IN_DEPTH and _SCALAR_TYPES.issuperset(map(type, raw)):
            return resolved
        items = [stand_in_deep_values(item, depth=depth + 1) for item in raw]
        if all(new is old for new, old in zip(items, raw, strict=True)):
            return resolved
        return tuple(items) if type(resolved) is tuple else items
    return value


def check_formats_argument(check_formats: object, call: str) -> None:
    """Raise ``TypeError``, naming ``call``, unless ``check_formats`` is a bool."""
    if not isinstance(check_formats, bool):
        raise TypeError(f"check_formats must be True or False, not {check_formats!r}; expected {call}")


def _check_validator_call(function: str, name: object, version: object, check_formats: object) -> None:
    call = _VALIDATOR_CALL.format(function)
    check_arguments(call, name, version)
    check_formats_argument(check_formats, call)


def _check_record_call(function: str, record: object, name: object, version: object, check_formats: object) -> None:
    call = _RECORD_CALL.format(function)
    if isinstance(record, str) and not isinstance(name, str):
        raise TypeError(f"{function}() takes the record first, then the schema name; expected {call}")
    check_arguments(call, name, version)
    check_formats_argument(check_formats, call)


def _jsonschema_rs() -> Any:
    try:
        import jsonschema_rs
    except ImportError as error:
        raise ImportError("validation needs jsonschema-rs: pip install 'oatschema[validate]'") from error
    return jsonschema_rs


def compile_schema(schema: dict[str, Any], *, check_formats: bool) -> "jsonschema_rs.Validator":
    """Return a jsonschema-rs validator for ``schema``, configured as every ``Validator`` is."""
    validator: jsonschema_rs.Validator = _jsonschema_rs().validator_for(
        schema, validate_formats=check_formats, mask=_MASK, formats={"date-time": _is_date_time}
    )
    return validator


def has_surrogate(record: Any) -> bool:
    """Return whether a string or property name in ``record`` holds an unpaired surrogate."""
    return next(_surrogate_paths(record, _scanned(record)), None) is not None


@lru_cache(maxsize=1)
def _reader() -> Any:
    return _jsonschema_rs().validator_for(_READER)


def _reads_as_json(record: Any) -> bool:
    try:
        return bool(_reader().is_valid(record))
    except ValueError:
        return False


class _Admitted:
    __slots__ = ("record", "scanned", "walked")

    def __init__(self, record: Any) -> None:
        self.record = record
        self.scanned = _scanned(record)
        self.walked = self.scanned is None
        if self.walked:
            check_json_data(record)

    @classmethod
    def plain(cls, record: Any) -> "_Admitted":
        """Admit ``record`` without checking it, for a record built of plain JSON data with no cycles."""
        admitted = cls.__new__(cls)
        admitted.record = record
        admitted.scanned = _scanned(record)
        admitted.walked = True
        return admitted

    def surrogates(self) -> Iterator[tuple[str | int, ...]]:
        return _surrogate_paths(self.record, self.scanned)

    def confirm(self) -> None:
        if self.walked:
            return
        self.walked = True
        if not _reads_as_json(self.record):
            check_json_data(self.record)


def _not_json(error: ValueError) -> TypeError:
    return TypeError(
        "the record must be JSON data (dict, list, str, int, float, bool or None); "
        "convert it with oatschema.to_json_data(record), which names any value that isn't"
    )


class Validator:
    """A compiled validator for one schema version.

    Formats (``date-time``, ``uri``, …) are checked unless ``check_formats`` is ``False``.
    Get one with ``get_validator``, which caches it. Requires the ``validate`` extra.
    """

    __module__ = "oatschema"
    __slots__ = ("_check_formats", "_error_type", "_name", "_validator", "_version")

    def __init__(self, name: SchemaName, version: str | None = None, *, check_formats: bool = True) -> None:
        _check_validator_call("Validator", name, version, check_formats)
        self._version = resolve(name, version)
        self._name = name
        self._check_formats = check_formats
        self._validator = compile_schema(get_schema(name, self._version), check_formats=check_formats)
        self._error_type = _jsonschema_rs().ValidationError

    def __repr__(self) -> str:
        formats = "" if self._check_formats else " check_formats=False"
        return f"<oatschema.Validator {self._name} {self._version}{formats}>"

    @property
    def schema_name(self) -> SchemaName:
        """The schema's name."""
        return self._name

    @property
    def schema_version(self) -> str:
        """The exact schema version."""
        return self._version

    @property
    def check_formats(self) -> bool:
        """Whether formats (``date-time``, ``uri``, …) are checked."""
        return self._check_formats

    @property
    def schema(self) -> dict[str, Any]:
        """The schema, as a new dict on every access."""
        return get_schema(self._name, self._version)

    def is_valid(self, record: Any) -> bool:
        """Return whether ``record`` conforms.

        A string or property name with an unpaired surrogate does not conform: RFC 7493 forbids them.
        Raises ``TypeError`` if ``record`` is not JSON data, wherever the value is: see ``to_json_data``.
        """
        return self._admitted_is_valid(_Admitted(record))

    def _admitted_is_valid(self, admitted: _Admitted) -> bool:
        if next(admitted.surrogates(), None) is None and self._verdict(admitted):
            return True
        admitted.confirm()
        return False

    def _verdict(self, admitted: _Admitted, *, stood_in: bool = False) -> bool:
        record = admitted.record if not stood_in else stand_in_deep_values(admitted.record)
        try:
            return bool(self._validator.is_valid(record))
        except ValueError as error:
            if stood_in or str(error) != _TOO_DEEP:
                admitted.confirm()
                raise _not_json(error) from None
        admitted.confirm()
        return self._verdict(admitted, stood_in=True)

    def validate(self, record: Any) -> None:
        """Raise ``ValidationError`` for an error in ``record``, if there is one.

        It stops at the first error jsonschema-rs finds, which is not always the first ``iter_errors`` yields.
        Raises ``TypeError`` if ``record`` is not JSON data, as ``is_valid`` does.
        """
        self._admitted_validate(_Admitted(record))

    def _admitted_validate(self, admitted: _Admitted) -> None:
        path = next(admitted.surrogates(), None)
        failure = self._surrogate_error(path) if path is not None else self._failure(admitted)
        if failure is not None:
            admitted.confirm()
            raise failure

    def _failure(self, admitted: _Admitted, *, stood_in: bool = False) -> ValidationError | None:
        record = admitted.record if not stood_in else stand_in_deep_values(admitted.record)
        try:
            self._validator.validate(record)
        except self._error_type as error:
            return self._convert(error)
        except ValueError as error:
            if stood_in or str(error) != _TOO_DEEP:
                admitted.confirm()
                raise _not_json(error) from None
        else:
            return None
        admitted.confirm()
        return self._failure(admitted, stood_in=True)

    def iter_errors(self, record: Any) -> Iterator[ValidationError]:
        """Return an iterator over every error in ``record``, as ``ValidationError``s.

        jsonschema-rs finds every error before the first is yielded, so use ``validate`` when one error is enough.
        The order is jsonschema-rs's: the same record gives the same order with the same jsonschema-rs version,
        but it may change between jsonschema-rs versions. Raises ``TypeError`` if ``record`` is not JSON data,
        as ``is_valid`` does. A record with an unpaired surrogate reports only those: the rest can't be checked.
        An unpaired surrogate more than 2,048 levels deep isn't reported. No bundled schema allows a record that deep,
        so such a record is still invalid, and its other errors are reported.
        """
        return self._admitted_iter_errors(_Admitted(record))

    def _admitted_iter_errors(self, admitted: _Admitted) -> Iterator[ValidationError]:
        paths = admitted.surrogates()
        first = next(paths, None)
        if first is not None:
            admitted.confirm()
            return map(self._surrogate_error, chain((first,), paths))
        errors = self._errors(admitted)
        first_error = next(errors, None)
        if first_error is None:
            return iter(())
        admitted.confirm()
        return map(self._convert, chain((first_error,), errors))

    def _errors(self, admitted: _Admitted, *, stood_in: bool = False) -> Iterator[Any]:
        record = admitted.record if not stood_in else stand_in_deep_values(admitted.record)
        try:
            return iter(self._validator.iter_errors(record))
        except ValueError as error:
            if stood_in or str(error) != _TOO_DEEP:
                admitted.confirm()
                raise _not_json(error) from None
        admitted.confirm()
        return self._errors(admitted, stood_in=True)

    def _surrogate_error(self, path: tuple[str | int, ...]) -> ValidationError:
        return ValidationError(_SURROGATE_MESSAGE, schema_name=self._name, schema_version=self._version, path=path)

    def _convert(self, error: Any) -> ValidationError:
        return ValidationError(
            shorten(error.message, _MESSAGE_LIMIT),
            schema_name=self._name,
            schema_version=self._version,
            path=tuple(error.instance_path),
            schema_path=tuple(error.schema_path),
        )


@lru_cache(maxsize=None, typed=True)
def _validator(name: SchemaName, version: str, check_formats: bool) -> Validator:
    return Validator(name, version, check_formats=check_formats)


@lru_cache(maxsize=None, typed=True)
def lookup(name: SchemaName, version: str | None, check_formats: bool) -> Validator:
    return _validator(name, resolve(name, version), check_formats)


def get_validator(name: SchemaName, version: str | None = None, *, check_formats: bool = True) -> Validator:
    """Return a cached ``Validator`` for the schema ``name`` in schema version ``version``.

    ``version`` follows the same rules as in ``get_schema``. Formats (``date-time``, ``uri``, …) are checked
    unless ``check_formats`` is ``False``. Requires the ``validate`` extra.

    Raises:
        ImportError: ``jsonschema-rs`` is not installed.
        ValueError: ``name`` is not a schema in any bundled version.
        LookupError: ``version`` is not bundled, or does not contain ``name``.
        TypeError: ``name`` is not a str, ``version`` is neither a str nor ``None``,
            or ``check_formats`` is not ``True`` or ``False``.
    """
    _check_validator_call("get_validator", name, version, check_formats)
    return lookup(name, version, check_formats)


def validate(record: Any, name: SchemaName, version: str | None = None, *, check_formats: bool = True) -> None:
    """Check ``record`` against the schema ``name`` in schema version ``version``, defaulting to ``SCHEMA_VERSION``.

    Raises ``ValidationError`` for the first error found; ``iter_errors`` returns every error.
    Before 1.0.0, a schema version may reject records that an older one accepted,
    so pass the version a record was written for. Formats (``date-time``, ``uri``, …) are checked
    unless ``check_formats`` is ``False``. Requires the ``validate`` extra.

    Raises:
        ValidationError: ``record`` does not conform. Other errors are as for ``get_validator``,
            and a ``TypeError`` for a str record with a non-str ``name`` says the arguments are swapped.
        TypeError: ``record`` is not JSON data, wherever the value is. The message gives the value's path and type,
            and names ``to_json_data`` if the value has an exact JSON form, such as a numpy float32.
    """
    _check_record_call("validate", record, name, version, check_formats)
    lookup(name, version, check_formats).validate(record)


def is_valid(record: Any, name: SchemaName, version: str | None = None, *, check_formats: bool = True) -> bool:
    """Return whether ``record`` conforms to the schema ``name`` in schema version ``version``.

    Arguments and errors are as for ``validate``, except that a non-conforming record returns ``False``.
    """
    _check_record_call("is_valid", record, name, version, check_formats)
    return lookup(name, version, check_formats).is_valid(record)


def iter_errors(
    record: Any, name: SchemaName, version: str | None = None, *, check_formats: bool = True
) -> Iterator[ValidationError]:
    """Return an iterator over every error in ``record`` against the schema ``name`` in schema version ``version``.

    Arguments and errors are as for ``validate``, except that each error is yielded rather than raised.
    The order is as described for ``Validator.iter_errors``.
    """
    _check_record_call("iter_errors", record, name, version, check_formats)
    return lookup(name, version, check_formats).iter_errors(record)
