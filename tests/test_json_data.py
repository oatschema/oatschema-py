# SPDX-FileCopyrightText: 2026 The OATS Authors
# SPDX-License-Identifier: Apache-2.0

import copy
import datetime
import json
import os
import re
import subprocess
import sys
import uuid
from collections import OrderedDict
from collections.abc import Callable
from decimal import Decimal
from enum import Enum, IntEnum, StrEnum
from pathlib import Path
from typing import Any, NamedTuple, cast

import pytest

import oatschema
from oatschema._json import format_path
from oatschema import (
    ValidationError,
    available_versions,
    check_numbers,
    get_schema,
    get_validator,
    is_valid,
    iter_errors,
    to_json_data,
    validate,
)

WITHOUT_NUMPY = os.environ.get("OATSCHEMA_TEST_WITHOUT_NUMPY") == "1"
np: Any = None if WITHOUT_NUMPY else pytest.importorskip("numpy")
VERSIONS = ["0.8.0", "0.9.0"]

pytestmark = pytest.mark.filterwarnings("ignore::oatschema.DroppedNumberWarning")


class Text(str):
    pass


class Whole(int):
    pass


class Real(float):
    pass


class Words(list[Any]):
    pass


class Pair(NamedTuple):
    first: int
    second: float


class Speed(StrEnum):
    FAST = "fast"


class Count(IntEnum):
    ONE = 1


class Ratio(float, Enum):
    HALF = 0.5


class Field(StrEnum):
    LABEL = "label"


class Colour(Enum):
    RED = "red"


class Odd(str):
    def __hash__(self) -> int:
        return 0

    def __eq__(self, other: object) -> bool:
        return other is self


def _case(value: Any, plain: Any) -> Any:
    return pytest.param(value, plain, id=f"{type(value).__name__}-{plain!r}"[:40])


CONVERTIBLE = [
    _case(Text("cat"), "cat"),
    _case(Whole(3), 3),
    _case(Real(0.5), 0.5),
    _case(Pair(1, 0.5), [1, 0.5]),
]
ACCEPTED = [
    _case((1, "a", None), [1, "a", None]),
    _case(Count.ONE, 1),
    _case(Speed.FAST, "fast"),
    _case(Ratio.HALF, 0.5),
    _case(OrderedDict(a=1), {"a": 1}),
    _case(Words([1, "a"]), [1, "a"]),
]
REFUSED = [
    Decimal("1.5"),
    Decimal("NaN"),
    datetime.datetime(2026, 12, 14, 10, 0),
    datetime.date(2026, 12, 14),
    uuid.UUID(int=1),
    b"cat",
    bytearray(b"cat"),
    {1, 2},
    frozenset({1}),
    1 + 2j,
    Colour.RED,
    object(),
]
KEYS_CONVERTIBLE = [Text("k")]
KEYS_REFUSED = [1, 1.5, True, None, b"k", (1,), Decimal(1)]

if np is not None:
    CONVERTIBLE += [
        _case(np.bool_(True), True),
        _case(np.int64(-3), -3),
        _case(np.uint64(2**64 - 1), 2**64 - 1),
        _case(np.float16(0.1), 0.0999755859375),
        _case(np.float32(0.1), 0.10000000149011612),
        _case(np.float64(0.5), 0.5),
        _case(np.str_("cat"), "cat"),
        _case(np.array(0.5), 0.5),
        _case(np.array(np.float32(0.1)), 0.10000000149011612),
        _case(np.array([1, 2], dtype=np.int8), [1, 2]),
        _case(np.array([[True, False]]), [[True, False]]),
        _case(np.array([0.1, 0.25], dtype=np.float32), [0.10000000149011612, 0.25]),
        _case(np.array(["cat", "dog"]), ["cat", "dog"]),
    ]
    REFUSED += [
        np.datetime64("2026-12-14T10:00:00"),
        np.timedelta64(5, "ns"),
        np.complex128(1 + 2j),
        np.bytes_(b"cat"),
        np.array([1 + 2j]),
        np.array([b"cat"]),
        np.array(["2026-12-14"], dtype="datetime64[D]"),
        np.array([0.5], dtype=object),
        np.ma.masked_array([1.0, 2.0], mask=[True, False]),
    ]
    if np.dtype(np.longdouble).itemsize > 8:
        REFUSED += [np.longdouble(1.5), np.array([1.5], dtype=np.longdouble)]
    else:
        CONVERTIBLE += [
            _case(np.longdouble(0.1), 0.1),
            _case(np.array(np.longdouble(0.1)), 0.1),
            _case(np.array([0.1, 0.25], dtype=np.longdouble), [0.1, 0.25]),
        ]
    KEYS_CONVERTIBLE.append(np.str_("k"))


def type_name(value: Any) -> str:
    kind = type(value)
    return kind.__qualname__ if kind.__module__ == "builtins" else f"{kind.__module__}.{kind.__qualname__}"


def described(value: Any) -> str:
    if np is not None and isinstance(value, np.ndarray):
        return f"{type_name(value)} of dtype {value.dtype}"
    return type_name(value)


def assert_plain(value: Any) -> None:
    assert type(value) in (dict, list, str, int, float, bool, type(None)), type(value)
    if type(value) is dict:
        for key, item in value.items():
            assert type(key) is str
            assert_plain(item)
    elif type(value) is list:
        for item in value:
            assert_plain(item)


def same(first: Any, second: Any) -> bool:
    return json.dumps(first) == json.dumps(second)


class Place(NamedTuple):
    name: oatschema.SchemaName
    path: str
    build: Callable[[Any], Any]


PLACES = [
    pytest.param(Place("classification", "", lambda value: value), id="top"),
    pytest.param(
        Place("classification", "attributes/k", lambda value: {"labels": [], "attributes": {"k": value}}), id="object"
    ),
    pytest.param(
        Place("classification", "vocabulary/1", lambda value: {"labels": [], "vocabulary": ["a", value]}), id="array"
    ),
    pytest.param(
        Place(
            "classification",
            "labels/0/attributes/k/0",
            lambda value: {"labels": [{"label": "a", "attributes": {"k": [value]}}]},
        ),
        id="deeper",
    ),
    pytest.param(
        Place("embedding", "vector/1", lambda value: {"vector": [0.5, value, 0.25], "model": "m"}), id="numbers"
    ),
    pytest.param(Place("generic", "data/k", lambda value: {"data": {"k": value}}), id="free"),
]


def validators(record: Any, name: oatschema.SchemaName, version: str) -> list[Callable[[], object]]:
    validator = get_validator(name, version)
    return [
        lambda: validate(record, name, version),
        lambda: is_valid(record, name, version),
        lambda: list(iter_errors(record, name, version)),
        lambda: validator.validate(record),
        lambda: validator.is_valid(record),
        lambda: list(validator.iter_errors(record)),
        lambda: is_valid(record, name, version, check_formats=False),
    ]


def every_entry_point(record: Any, name: oatschema.SchemaName, version: str) -> list[Callable[[], object]]:
    return [*validators(record, name, version), lambda: check_numbers(record, name, version)]


def outcome(call: Callable[[], object]) -> Any:
    try:
        result = call()
    except ValidationError as error:
        return ("invalid", error.path, error.keyword)
    if isinstance(result, list):
        return sorted((error.path, error.keyword) for error in result)
    return result


@pytest.mark.parametrize(("value", "plain"), [*CONVERTIBLE, *ACCEPTED])
@pytest.mark.parametrize("place", PLACES)
def test_to_json_data_converts_exactly_wherever_the_value_is(value: Any, plain: Any, place: Place) -> None:
    record = place.build(value)
    before = copy.deepcopy(record)
    converted = to_json_data(record)
    assert_plain(converted)
    assert same(converted, place.build(plain))
    assert converted == place.build(plain)
    assert repr(record) == repr(before)
    assert converted is not record


def test_float32_keeps_its_exact_value_not_its_short_text() -> None:
    if np is None:
        pytest.skip("needs numpy")
    value = np.float32(0.1)
    converted = to_json_data([value])[0]
    assert converted == 0.10000000149011612 != 0.1
    assert np.float32(json.loads(json.dumps(converted))) == value


def test_bool_stays_a_bool_and_ints_stay_ints() -> None:
    values: list[Any] = [True, 1, 2**80, Count.ONE]
    if np is not None:
        values += [np.bool_(False), np.int64(1), np.array([True, False])]
    converted = to_json_data(values)
    assert [type(item) for item in converted[:4]] == [bool, int, int, int]
    if np is not None:
        assert [type(item) for item in converted[4:6]] == [bool, int]
        assert [type(item) for item in converted[6]] == [bool, bool]


def test_numbers_are_not_checked() -> None:
    nan = to_json_data({"x": [Real("nan"), float("inf"), -0.0]})
    assert str(nan) == "{'x': [nan, inf, -0.0]}"


def test_to_json_data_copies_and_never_changes_the_record() -> None:
    inner = {"b": [1, 2]}
    record = {"a": inner, "c": [inner, (3,)], "d": Text("x")}
    converted = to_json_data(record)
    assert converted == {"a": {"b": [1, 2]}, "c": [{"b": [1, 2]}, [3]], "d": "x"}
    assert converted["a"] is not inner and converted["a"]["b"] is not inner["b"]
    assert converted["c"][0] is not converted["a"]
    assert record == {"a": {"b": [1, 2]}, "c": [inner, (3,)], "d": "x"} and type(record["d"]) is Text


@pytest.mark.parametrize("record", [{}, [], "a", 1, 0.5, True, None, {"a": [1, {"b": None}]}])
def test_plain_record_is_returned_as_an_equal_copy(record: Any) -> None:
    converted = to_json_data(record)
    assert converted == record and same(converted, record)
    if isinstance(record, (dict, list)):
        assert converted is not record


@pytest.mark.parametrize("value", REFUSED, ids=lambda value: type(value).__name__)
@pytest.mark.parametrize("place", PLACES)
def test_to_json_data_refuses_a_value_with_no_exact_json_form(value: Any, place: Place) -> None:
    with pytest.raises(TypeError) as caught:
        to_json_data(place.build(value))
    assert str(caught.value) == (
        f"the value at /{place.path} has type {described(value)}, which has no exact JSON form; "
        "a record must be JSON data (dict, list, str, int, float, bool or None)"
    )


@pytest.mark.parametrize("key", KEYS_CONVERTIBLE, ids=lambda key: type(key).__name__)
def test_str_like_property_names_become_str(key: Any) -> None:
    converted = to_json_data({"a": [{key: 1, "b": 2}], key + "2": 3, Speed.FAST: 4})
    assert converted == {"a": [{"k": 1, "b": 2}], "k2": 3, "fast": 4}
    assert_plain(converted)


@pytest.mark.parametrize("key", KEYS_REFUSED, ids=lambda key: type(key).__name__)
@pytest.mark.parametrize("where", [(), ("a", 0)])
def test_property_name_that_is_not_a_str_is_refused(key: Any, where: tuple[Any, ...]) -> None:
    record: Any = {key: 1}
    for part in reversed(where):
        record = [record] if isinstance(part, int) else {part: record}
    with pytest.raises(TypeError) as caught:
        to_json_data(record)
    assert str(caught.value) == (
        f"a property name in the object at /{'/'.join(map(str, where))} has type {type_name(key)}, "
        "which has no exact JSON form; property names must be str"
    )


def test_property_names_that_become_the_same_str_are_refused() -> None:
    with pytest.raises(TypeError, match="two property names in the object at /a, of type dict, are the same str"):
        to_json_data({"a": {Odd("k"): 1, "k": 2}})
    with pytest.raises(
        TypeError, match="two property names in the object at /attributes/a, of type dict, are the same str"
    ):
        check_numbers({"labels": [], "attributes": {"a": {Odd("k"): 1, "k": 2}}}, "classification")


def test_record_that_contains_itself_is_refused() -> None:
    cyclic: list[Any] = [1]
    cyclic.append(cyclic)
    looped: dict[str, Any] = {"labels": []}
    looped["labels"].append({"label": "a", "attributes": {"k": looped}})
    for record, path in ((cyclic, "1"), ({"a": cyclic}, "a/1"), (looped, "labels/0/attributes/k")):
        message = f"^the value at /{path} has type (list|dict) and contains itself, so it has no JSON form$"
        with pytest.raises(TypeError, match=message):
            to_json_data(record)


def test_repeated_values_are_not_cycles() -> None:
    shared = {"x": [1.5]}
    record = {"a": shared, "b": [shared, shared]}
    assert to_json_data(record) == {"a": shared, "b": [shared, shared]}
    assert is_valid({"labels": [{"label": "a", "attributes": shared}] * 3}, "classification") is False


def test_deep_record_is_converted() -> None:
    deep: Any = Text("x")
    for _ in range(100_000):
        deep = (deep,)
    converted = to_json_data(deep)
    for _ in range(100_000):
        assert type(converted) is list
        converted = converted[0]
    assert type(converted) is str


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize(("value", "plain"), CONVERTIBLE)
@pytest.mark.parametrize("place", PLACES)
def test_validators_tell_you_to_convert_a_value_with_an_exact_json_form(
    value: Any, plain: Any, place: Place, version: str
) -> None:
    record = place.build(value)
    for call in validators(record, place.name, version):
        with pytest.raises(TypeError) as caught:
            call()
        assert str(caught.value) == (
            f"the value at /{place.path} has type {described(value)}, not a JSON type; convert the record with "
            "oatschema.to_json_data(record), which keeps every value exactly"
        )
        assert "not JSON data" not in str(caught.value)
        assert caught.value.__cause__ is None and not isinstance(caught.value, ValueError)


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("value", REFUSED, ids=lambda value: type(value).__name__)
@pytest.mark.parametrize("place", PLACES)
def test_every_entry_point_refuses_a_value_with_no_exact_json_form(value: Any, place: Place, version: str) -> None:
    record = place.build(value)
    message = (
        f"the value at /{place.path} has type {described(value)}, which has no exact JSON form; "
        "a record must be JSON data (dict, list, str, int, float, bool or None)"
    )
    for call in every_entry_point(record, place.name, version):
        with pytest.raises(TypeError) as caught:
            call()
        assert str(caught.value) == message


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize(("value", "plain"), ACCEPTED)
@pytest.mark.parametrize("place", PLACES)
def test_validators_read_accepted_values_as_their_plain_form(
    value: Any, plain: Any, place: Place, version: str
) -> None:
    record = place.build(value)
    converted = place.build(plain)
    for call, plain_call in zip(
        validators(record, place.name, version), validators(converted, place.name, version), strict=True
    ):
        assert outcome(call) == outcome(plain_call)


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize(("value", "plain"), [*CONVERTIBLE, *ACCEPTED])
@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("on_bad_number", ["drop", "raise"])
def test_check_numbers_converts_as_to_json_data_does(
    value: Any, plain: Any, place: Place, version: str, on_bad_number: Any
) -> None:
    record = place.build(value)
    converted = to_json_data(record)
    try:
        expected = check_numbers(converted, place.name, version, on_bad_number=on_bad_number)
    except ValidationError as error:
        with pytest.raises(ValidationError) as caught:
            check_numbers(record, place.name, version, on_bad_number=on_bad_number)
        assert (caught.value.path, caught.value.keyword) == (error.path, error.keyword)
        return
    checked = check_numbers(record, place.name, version, on_bad_number=on_bad_number)
    assert_plain(checked.record)
    assert checked.record == expected.record and same(checked.record, expected.record)
    assert checked.dropped == expected.dropped
    path = tuple(int(part) if part.isdigit() else part for part in place.path.split("/") if part)
    conversions = {item.path: item for item in checked.converted}
    drops = {item.path: item.value for item in checked.dropped}
    assert conversions[path].before is value if path in conversions else drops[path] is value
    assert {item.path for item in expected.converted} <= set(conversions)


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("key", KEYS_CONVERTIBLE, ids=lambda key: type(key).__name__)
def test_str_like_property_names_are_converted_by_check_numbers_and_refused_by_validators(
    key: Any, version: str
) -> None:
    record = {"labels": [{"label": "a", "attributes": {key: 1}}]}
    checked = check_numbers(record, "classification", version)
    assert checked.record == {"labels": [{"label": "a", "attributes": {"k": 1}}]}
    assert type(next(iter(checked.record["labels"][0]["attributes"]))) is str
    for call in validators(record, "classification", version):
        with pytest.raises(TypeError) as caught:
            call()
        assert str(caught.value) == (
            f"a property name in the object at /labels/0/attributes has type {type_name(key)}, not str; "
            "convert the record with oatschema.to_json_data(record), which keeps every value exactly"
        )


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("key", KEYS_REFUSED, ids=lambda key: type(key).__name__)
def test_property_names_that_are_not_str_are_refused_everywhere(key: Any, version: str) -> None:
    record = {"labels": [{"label": "a", "attributes": {key: 1}}]}
    for call in every_entry_point(record, "classification", version):
        with pytest.raises(TypeError) as caught:
            call()
        assert str(caught.value) == (
            f"a property name in the object at /labels/0/attributes has type {type_name(key)}, "
            "which has no exact JSON form; property names must be str"
        )


@pytest.mark.parametrize("version", VERSIONS)
def test_str_enum_property_name_is_read_as_its_value(version: str) -> None:
    assert is_valid({"labels": [{Field.LABEL: "a"}]}, "classification", version) is True
    assert is_valid({"labels": [{Speed.FAST: "a"}]}, "classification", version) is False


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("value", [Decimal("1.5"), Decimal("1"), Decimal("1E+2"), Decimal("NaN")], ids=str)
def test_decimal_is_refused_by_all_four(value: Decimal, version: str) -> None:
    record = {"labels": [{"label": "a", "score": value}]}
    for call in every_entry_point(record, "classification", version):
        with pytest.raises(TypeError, match="at /labels/0/score has type decimal.Decimal, which has no exact JSON"):
            call()


@pytest.mark.parametrize("version", VERSIONS)
def test_a_record_that_contains_itself_is_refused_by_all_four(version: str) -> None:
    cyclic: list[Any] = []
    cyclic.append(cyclic)
    for record in ({"labels": [], "attributes": {"k": cyclic}}, {"labels": [cyclic]}, cyclic):
        for call in every_entry_point(record, "classification", version):
            with pytest.raises(TypeError, match="contains itself, so it has no JSON form"):
                call()


@pytest.mark.parametrize("version", VERSIONS)
def test_numbers_in_a_list_get_the_same_verdict_from_is_valid_and_validate(version: str) -> None:
    values: list[Any] = [Real(0.1), Whole(2)]
    if np is not None:
        values = [np.float32(0.1), np.float64(0.2)]
    record = {"vector": values, "model": "m"}
    for call in validators(record, "embedding", version):
        with pytest.raises(TypeError, match="at /vector/0 has type .*to_json_data"):
            call()
    converted = to_json_data(record)
    assert is_valid(converted, "embedding", version) is True
    validate(converted, "embedding", version)


@pytest.mark.parametrize("version", VERSIONS)
def test_type_is_checked_before_anything_else(version: str) -> None:
    for extra in ({"label": "\ud800"}, {"label": "x" * 300}, {}):
        record = {"labels": [extra], "vocabulary": [Text("a")]}
        for call in validators(record, "classification", version):
            with pytest.raises(TypeError, match="at /vocabulary/0 has type"):
                call()


@pytest.mark.parametrize("depth", [3, 300, 3000])
def test_a_value_is_found_at_any_depth(depth: int) -> None:
    def nested(value: Any) -> Any:
        for _ in range(depth):
            value = [value]
        return {"labels": [], "attributes": {"k": value}}

    path = format_path(("attributes", "k", *[0] * depth))
    for value, message in ((Text("a"), "to_json_data"), (Decimal(1), "no exact JSON form")):
        for call in validators(nested(value), "classification", "0.9.0"):
            with pytest.raises(TypeError) as caught:
                call()
            assert str(caught.value).startswith(f"the value at /{path} has type {described(value)}")
            assert message in str(caught.value) and len(str(caught.value)) < 1200
    assert is_valid(to_json_data(nested(Text("a"))), "classification") is False


def _closed(schema: Any, root: dict[str, Any]) -> bool:
    if schema is False:
        return True
    if not isinstance(schema, dict):
        return False
    if "const" in schema or "enum" in schema:
        return True
    parts = list(schema.get("allOf", ()))
    if "$ref" in schema:
        target: Any = root
        for part in schema["$ref"].removeprefix("#/").split("/"):
            target = target[part]
        parts.append(target)
    if any(_closed(part, root) for part in parts):
        return True
    if any(key in schema and all(_closed(part, root) for part in schema[key]) for key in ("anyOf", "oneOf")):
        return True
    kinds = schema.get("type", ["object", "array"])
    kinds = kinds if isinstance(kinds, list) else [kinds]
    if "object" in kinds:
        values = [*schema.get("properties", {}).values(), *schema.get("patternProperties", {}).values()]
        if "additionalProperties" not in schema:
            return False
        if not all(_closed(value, root) for value in [*values, schema["additionalProperties"]]):
            return False
    if "array" in kinds:
        if "items" not in schema:
            return False
        if not all(_closed(value, root) for value in [*schema.get("prefixItems", ()), schema["items"]]):
            return False
    return True


def test_no_bundled_schema_accepts_a_container_it_does_not_describe() -> None:
    for version in available_versions():
        for path in (Path(oatschema.__file__).parent / "schemas" / version).glob("*.json"):
            if path.name != "MANIFEST.json":
                schema = get_schema(cast(Any, path.stem), version)
                assert _closed(schema, schema), (version, path.stem)


def test_to_json_data_needs_neither_numpy_nor_the_validate_extra() -> None:
    script = """
import sys
sys.modules["numpy"] = None
sys.modules["jsonschema_rs"] = None
from decimal import Decimal
import oatschema
class Text(str):
    pass
assert oatschema.to_json_data({Text("k"): (Text("v"), 1.5)}) == {"k": ["v", 1.5]}
try:
    oatschema.to_json_data([Decimal(1)])
except TypeError as error:
    assert "at /0 has type decimal.Decimal" in str(error)
else:
    raise AssertionError("Decimal was not refused")
"""
    subprocess.run([sys.executable, "-c", script], check=True)


@pytest.mark.skipif(WITHOUT_NUMPY, reason="already running without numpy")
def test_every_rule_holds_without_numpy() -> None:
    script = (
        "import sys; sys.modules['numpy'] = None; import pytest; "
        f"sys.exit(pytest.main(['-q', '-p', 'no:cacheprovider', '-W', 'error::pytest.PytestUnraisableExceptionWarning', {__file__!r}]))"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        env={**os.environ, "OATSCHEMA_TEST_WITHOUT_NUMPY": "1"},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout[-3000:]
    assert " passed" in result.stdout


def test_numpy_is_never_imported_by_oatschema() -> None:
    script = """
import sys
import oatschema
oatschema.to_json_data({"a": (1, 2.5)})
oatschema.check_numbers({"labels": [{"label": "a", "score": 0.5}]}, "classification")
oatschema.is_valid({"labels": []}, "classification")
assert "numpy" not in sys.modules
"""
    subprocess.run([sys.executable, "-c", script], check=True)


def test_numpy_array_subclasses_with_an_exact_form_are_converted(tmp_path: Path) -> None:
    if np is None:
        pytest.skip("needs numpy")
    mapped = np.memmap(tmp_path / "values", dtype="float32", mode="w+", shape=(2,))
    mapped[:] = [0.1, 0.5]
    for value, plain in (
        (mapped, [0.10000000149011612, 0.5]),
        (np.array([[1, 2]]).view(type("Grid", (np.ndarray,), {})), [[1, 2]]),
    ):
        converted = to_json_data({"k": value})
        assert converted == {"k": plain}
        assert_plain(converted)
        with pytest.raises(TypeError, match="to_json_data"):
            is_valid({"labels": [], "attributes": {"k": value}}, "classification")


@pytest.mark.parametrize("version", VERSIONS)
def test_every_entry_point_gives_the_same_path_for_a_cycle(version: str) -> None:
    cyclic: list[Any] = []
    cyclic.append(cyclic)
    for record, path in (
        ({"labels": [cyclic]}, "labels/0/0"),
        (cyclic, "0"),
        ({"labels": [], "attributes": {"k": cyclic}}, "attributes/k/0"),
    ):
        message = f"^the value at /{path} has type list and contains itself, so it has no JSON form$"
        with pytest.raises(TypeError, match=message):
            to_json_data(record)
        for call in every_entry_point(record, "classification", version):
            with pytest.raises(TypeError, match=message):
                call()


def test_check_numbers_reports_an_object_whose_property_names_it_converts() -> None:
    for key in (Text("label"), Field.LABEL, *([np.str_("label")] if np is not None else [])):
        label = {key: "cat", "score": Real(0.5)}
        checked = check_numbers({"labels": [label]}, "classification")
        assert checked.record == {"labels": [{"label": "cat", "score": 0.5}]}
        assert [type(name) for name in checked.record["labels"][0]] == [str, str]
        assert [(item.path, item.before is label) for item in checked.converted] == [
            (("labels", 0, "score"), False),
            (("labels", 0), True),
        ]
        assert checked.converted[1].after == {"label": "cat", "score": 0.5}


def test_check_numbers_reports_converted_property_names_where_no_schema_describes_them() -> None:
    from oatschema._numbers import _planner, _resolve, _Walk

    walk = _Walk()
    inner = {Text("b"): 1}
    checked = walk.visit(
        {"a": [inner], Text("c"): 2}, _planner("classification", "0.9.0").top.child("extra"), ("x",), None, None
    )
    assert checked == {"a": [{"b": 1}], "c": 2}
    assert [_resolve(item.path) for item in walk.converted] == [("x", "a", 0), ("x",)]
    assert walk.converted[0].before is inner


def test_a_container_check_numbers_converts_is_reported_once() -> None:
    from oatschema._numbers import _planner, _resolve, _Walk

    extra = _planner("classification", "0.9.0").top.child("extra")
    values: list[Any] = [(1, [2]), OrderedDict(a=[1]), Words([1])]
    if np is not None:
        values.append(np.array([[1, 2]]))
    for value in values:
        walk = _Walk()
        walk.visit(value, extra, ("x",), None, None)
        assert [_resolve(item.path) for item in walk.converted] == [("x",)]
        assert walk.converted[0].before is value


def _reordered(**values: Any) -> OrderedDict[str, Any]:
    mapping = OrderedDict(values)
    mapping.move_to_end(next(iter(values)))
    return mapping


def test_to_json_data_keeps_the_order_of_a_mapping() -> None:
    mapping = _reordered(a=1, b=[2], c={"d": 3})
    assert list(mapping) == ["b", "c", "a"]
    for record in (mapping, {"k": [mapping]}):
        converted = to_json_data(record)
        assert json.dumps(converted) == json.dumps(record)


@pytest.mark.parametrize("version", VERSIONS)
def test_check_numbers_keeps_the_order_of_a_mapping_and_of_what_it_reports(version: str) -> None:
    attributes = _reordered(a=float("nan"), b=float("inf"), c=Real(0.5), d=Text("x"))
    label = _reordered(label="cat", score=0.5, attributes=attributes)
    with pytest.warns(oatschema.DroppedNumberWarning, match=r"/labels/0/attributes/b .*/labels/0/attributes/a "):
        checked = check_numbers({"labels": [label]}, "classification", version)
    assert list(checked.record["labels"][0]) == ["score", "attributes", "label"]
    assert list(checked.record["labels"][0]["attributes"]) == ["c", "d"]
    assert [item.path for item in checked.dropped] == [
        ("labels", 0, "attributes", "b"),
        ("labels", 0, "attributes", "a"),
    ]
    assert [item.path for item in checked.converted] == [
        ("labels", 0, "attributes", "c"),
        ("labels", 0, "attributes", "d"),
        ("labels", 0, "attributes"),
        ("labels", 0),
    ]


def test_check_numbers_keeps_the_order_of_a_mapping_no_schema_describes() -> None:
    from oatschema._numbers import _planner, _resolve, _Walk

    walk = _Walk()
    checked = walk.visit(
        {"m": _reordered(a=-0.0, b=-0.0)}, _planner("classification", "0.9.0").top.child("extra"), ("x",), None, None
    )
    assert list(checked["m"]) == ["b", "a"]
    assert [_resolve(item.path) for item in walk.converted] == [("x", "m", "b"), ("x", "m", "a"), ("x", "m")]


def test_numpy_string_dtype_arrays_are_converted() -> None:
    if np is None or not hasattr(np, "dtypes") or not hasattr(np.dtypes, "StringDType"):
        pytest.skip("needs numpy's StringDType")
    string = np.dtypes.StringDType
    for array, plain in (
        (np.array(["cat", "dog"], dtype=string()), ["cat", "dog"]),
        (np.array([["cat"], [None]], dtype=string(na_object=None)), [["cat"], [None]]),
        (np.array(["cat", "NA"], dtype=string(na_object="NA")), ["cat", "NA"]),
    ):
        converted = to_json_data({"k": array})
        assert converted == {"k": plain}
        assert_plain(converted)
        with pytest.raises(TypeError, match=r"has type numpy\.ndarray of dtype StringDType\(.*\), not a JSON type"):
            is_valid({"labels": [], "vocabulary": array}, "classification")
    checked = check_numbers({"labels": [], "vocabulary": np.array(["cat"], dtype=string())}, "classification")
    assert checked.record["vocabulary"] == ["cat"]
    assert [item.path for item in checked.converted] == [("vocabulary",)]
    odd = np.array(["cat"], dtype=string(na_object=np.int64(3)))
    message = (
        r"^the value at /k has type numpy\.ndarray of dtype StringDType\(na_object=.*\), whose missing-value marker "
        r"has type numpy\.int64, not a JSON type; a record must be JSON data"
    )
    with pytest.raises(TypeError, match=message):
        to_json_data({"k": odd})


@pytest.mark.parametrize("dtype", ["object", "complex128", "datetime64[s]", "S3", "V4"])
def test_an_array_with_no_exact_json_form_is_refused_naming_its_dtype(dtype: str) -> None:
    if np is None:
        pytest.skip("needs numpy")
    array = np.zeros(2, dtype=dtype)
    for call in (
        lambda: to_json_data({"k": array}),
        *every_entry_point({"labels": [], "attributes": {"k": array}}, "classification", "0.9.0"),
    ):
        with pytest.raises(
            TypeError, match=rf"has type numpy\.ndarray of dtype {re.escape(str(array.dtype))}, which has no exact"
        ):
            call()


def test_numpy_longdouble_is_converted_only_where_it_is_a_double() -> None:
    if np is None:
        pytest.skip("needs numpy")
    values = [np.longdouble(0.1), np.array(np.longdouble(0.1)), np.array([[0.1]], dtype=np.longdouble)]
    if np.dtype(np.longdouble).itemsize <= 8:
        converted = to_json_data(values)
        assert_plain(converted)
        assert converted == [0.1, 0.1, [[0.1]]]
        assert json.loads(json.dumps(converted)) == converted
    else:
        for value in values:
            with pytest.raises(TypeError, match=r"numpy\.(longdouble|ndarray of dtype float128), which has no exact"):
                to_json_data([value])


def numpy_values() -> list[Any]:
    if np is None:
        return []
    kinds = [
        np.dtype(kind)
        for kind in (
            *(np.bool_, np.byte, np.ubyte, np.short, np.ushort, np.intc, np.uintc, np.long, np.ulong),
            *(np.longlong, np.ulonglong, np.int8, np.int16, np.int32, np.int64, np.uint8, np.uint16),
            *(np.uint32, np.uint64, np.half, np.single, np.double, np.longdouble, np.str_),
        )
        if np.dtype(kind).kind != "f" or np.dtype(kind).itemsize <= 8
    ]
    dtypes = [dtype for index, dtype in enumerate(kinds) if not any(dtype is seen for seen in kinds[:index])]
    dtypes += [dtype.newbyteorder() for dtype in dtypes if dtype.itemsize > 1 and dtype.kind != "U"]
    if hasattr(np, "dtypes") and hasattr(np.dtypes, "StringDType"):
        dtypes += [np.dtypes.StringDType(), np.dtypes.StringDType(na_object=None)]
    values: list[Any] = []
    for dtype in dtypes:
        grid = np.ones((3, 2), dtype=dtype) if dtype.kind not in "UT" else np.full((3, 2), "a", dtype=dtype)
        values += [
            pytest.param(value, id=f"{dtype}-{dtype.char}-{shape}")
            for shape, value in (
                ("scalar", grid[0, 0]),
                ("0d", grid[0, 0, ...]),
                ("1d", grid[0]),
                ("2d", grid),
                ("strided", grid[::2, 1]),
                ("subclass", grid.view(np.matrix)),
            )
            if isinstance(value, (np.generic, np.ndarray))
        ]
    values += [
        pytest.param(type("Sub", (dtype.type,), {})(1.5), id=f"{dtype}-{dtype.char}-scalar-subclass")
        for dtype in dtypes
        if dtype.kind == "f" and dtype.isnative
    ]
    return values


@pytest.mark.parametrize("value", numpy_values())
@pytest.mark.parametrize("place", PLACES)
def test_every_numpy_kind_and_size_becomes_plain_json_types(value: Any, place: Place) -> None:
    expected = value.tolist() if isinstance(value, np.ndarray) else value.item()
    record = place.build(value)
    converted = to_json_data(record)
    assert_plain(converted)
    assert converted == place.build(expected)
    assert json.loads(json.dumps(converted)) == converted
    for version in VERSIONS:
        try:
            checked = check_numbers(record, place.name, version)
        except ValidationError:
            with pytest.raises(ValidationError):
                check_numbers(converted, place.name, version)
            continue
        assert_plain(checked.record)
        assert checked.record == check_numbers(converted, place.name, version).record
        for call, plain_call in zip(
            validators(record, place.name, version), validators(converted, place.name, version), strict=True
        ):
            with pytest.raises(TypeError, match="to_json_data"):
                call()
            plain_call()


class Labelled(str, Enum):
    def __new__(cls, text: str, value: Any) -> "Labelled":
        member = str.__new__(cls, text)
        member._value_ = value
        return member

    CAT = ("cat", 3)


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize(
    ("member", "kinds"),
    [(Labelled.CAT, "a str but whose value is of type int")],
)
def test_an_enum_member_whose_value_has_another_type_is_refused_everywhere(
    member: Enum, kinds: str, version: str
) -> None:
    message = rf"has type {type_name(member)}, an enum member that is {kinds}, so it has no single JSON form"
    with pytest.raises(TypeError, match=message):
        to_json_data({"k": member})
    for call in every_entry_point({"labels": [], "attributes": {"k": member}}, "classification", version):
        with pytest.raises(TypeError, match=message):
            call()


@pytest.mark.parametrize("version", VERSIONS)
def test_an_enum_property_name_whose_value_is_not_a_str_is_refused_everywhere(version: str) -> None:
    message = (
        rf"property name in the object at /labels/0 has type {type_name(Labelled.CAT)}, an enum member that is a str"
    )
    with pytest.raises(TypeError, match=message):
        to_json_data({"labels": [{Labelled.CAT: "x"}]})
    for call in every_entry_point({"labels": [{Labelled.CAT: "x"}]}, "classification", version):
        with pytest.raises(TypeError, match=message):
            call()


class Exported(dict[str, Any]):
    def __buffer__(self, flags: int) -> memoryview:
        return memoryview(b"x")


class ExportedColour(Enum):
    RED = "red"

    def __buffer__(self, flags: int) -> memoryview:
        return memoryview(b"x")


@pytest.mark.parametrize("version", VERSIONS)
def test_an_object_that_exports_a_buffer_gets_the_same_verdict(version: str) -> None:
    for record, path in (
        ({"labels": [Exported(label="cat", score=Decimal("0.5"))]}, "labels/0/score"),
        ({"labels": [{"label": ExportedColour.RED}]}, "labels/0/label"),
    ):
        with pytest.raises(TypeError, match=f"^the value at /{path} has type .*, which has no exact JSON form"):
            to_json_data(record)
        for call in every_entry_point(record, "classification", version):
            with pytest.raises(TypeError, match=f"^the value at /{path} has type .*, which has no exact JSON form"):
                call()
    assert is_valid({"labels": [Exported(label="\ud800")]}, "classification", version) is False


class Hiding(dict[str, Any]):
    def items(self) -> Any:
        return [(key, value) for key, value in dict.items(self) if key != "score"]


@pytest.mark.parametrize("version", VERSIONS)
def test_validators_read_what_a_dict_subclass_holds_not_what_its_items_method_says(version: str) -> None:
    record = {"labels": [Hiding(label="cat", score=Decimal("0.5"))]}
    for call in validators(record, "classification", version):
        with pytest.raises(TypeError, match="^the value at /labels/0/score has type decimal.Decimal"):
            call()
    assert is_valid({"labels": [Hiding(label="cat", score="\ud800")]}, "classification", version) is False


@pytest.mark.skipif(sys.version_info < (3, 12), reason="needs __buffer__")
def test_a_pickle_buffer_is_refused_with_its_path() -> None:
    import pickle

    value = pickle.PickleBuffer(Exported())
    for call in every_entry_point({"labels": [], "attributes": {"k": value}}, "classification", "0.9.0"):
        with pytest.raises(TypeError, match="^the value at /attributes/k has type pickle.PickleBuffer, which has no"):
            call()


def test_shared_values_are_checked_without_a_copy_of_each() -> None:
    import tracemalloc

    attributes = {f"k{index}": "v" * 64 for index in range(16)}
    record = {"labels": [{"label": "cat", "attributes": attributes} for _ in range(10_000)]}
    tracemalloc.start()
    try:
        assert is_valid(record, "classification") is True
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 2_000_000


@pytest.mark.parametrize("before", [0, 1, 2, 65_530, 65_533, 65_534, 65_535, 65_536, 200_000])
def test_a_surrogate_is_found_wherever_the_record_is_split_into_chunks(before: int) -> None:
    for text in ("a" * before + "\ud800", "a" * before + "\ud800" + "b" * 70_000):
        record = {"labels": [{"label": "cat"}], "vocabulary": ["x" * before, text]}
        assert is_valid(record, "classification") is False


def test_a_very_deep_record_gets_a_verdict_at_a_raised_recursion_limit() -> None:
    script = """
import sys
sys.setrecursionlimit(1_000_000)
import oatschema
deep = []
inner = deep
for _ in range(200_000):
    inner.append([])
    inner = inner[0]
record = {"labels": [], "attributes": {"k": deep}}
print(oatschema.is_valid(record, "classification"))
print(len(list(oatschema.iter_errors(record, "classification"))) > 0)
for call in (oatschema.validate, oatschema.check_numbers):
    try:
        call(record, "classification")
    except oatschema.ValidationError:
        print("invalid")
print(type(oatschema.to_json_data(record)).__name__)
"""
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=600)
    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout.split() == ["False", "True", "invalid", "invalid", "dict"]


def _member(base: type, own: Any, value: Any) -> Any:
    def make(cls: Any, *args: Any) -> Any:
        member: Any = base.__new__(cls, own)
        member._value_ = value
        return member

    return cast(Any, Enum)("Odd" + base.__name__.title(), {"__new__": make, "M": ()}, type=base).M


ONE_FORM_CASES = [
    pytest.param(str, "ok", "\ud800", id="str-surrogate-value"),
    pytest.param(str, "\ud800", "ok", id="str-surrogate-text"),
    pytest.param(str, "cat", "dog", id="str"),
    pytest.param(int, 0, 5, id="int"),
    pytest.param(float, 0.0, -0.0, id="float-sign"),
    pytest.param(float, 0.5, 0.25, id="float"),
]


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize(("base", "own", "value"), ONE_FORM_CASES)
def test_an_enum_member_whose_value_differs_from_itself_is_refused_everywhere(
    base: type, own: Any, value: Any, version: str
) -> None:
    member = _member(base, own, value)
    assert member.value == value or base is float
    message = rf"an enum member whose value differs from the {base.__name__} it is, so it has no single JSON form"
    with pytest.raises(TypeError, match=message):
        to_json_data({"k": member})
    for call in every_entry_point({"labels": [], "attributes": {"k": member}}, "classification", version):
        with pytest.raises(TypeError, match="^the value at /attributes/k has type .*" + message):
            call()
    if base is str:
        for call in (
            lambda: to_json_data({"labels": [{member: "x"}]}),
            *every_entry_point({"labels": [{member: "x"}]}, "classification", version),
        ):
            with pytest.raises(TypeError, match="^a property name in the object at /labels/0 has type .*" + message):
                call()


def test_an_enum_member_whose_value_is_itself_still_converts() -> None:
    nan = _member(float, float("nan"), float("nan"))
    converted = to_json_data([Speed.FAST, Count.ONE, Ratio.HALF, nan])
    assert converted[:3] == [Speed.FAST.value, Count.ONE.value, Ratio.HALF.value]
    assert converted[3] != converted[3]
    assert [type(item) for item in converted] == [str, int, float, float]


class Reversed(list[Any]):
    def __iter__(self) -> Any:
        return reversed(list(list.__iter__(self)))


class ReversedPair(tuple[Any, ...]):
    def __iter__(self) -> Any:
        return reversed(tuple(tuple.__iter__(self)))


def test_to_json_data_reads_a_list_or_tuple_subclass_as_json_dumps_does() -> None:
    for value in (Reversed(["a", "b"]), ReversedPair(("a", "b")), Reversed([["a", "b"], ReversedPair((1, 2))])):
        assert json.dumps(to_json_data({"k": value})) == json.dumps({"k": value})
    record = {"labels": [], "vocabulary": Reversed(["a", "b"])}
    assert (
        to_json_data(record)
        == check_numbers(record, "classification").record
        == {"labels": [], "vocabulary": ["b", "a"]}
    )


@pytest.mark.parametrize("version", VERSIONS)
def test_validators_read_what_a_list_subclass_holds_not_what_it_iterates(version: str) -> None:
    class Hiding(list[Any]):
        def __iter__(self) -> Any:
            return iter([item for item in list.__iter__(self) if not isinstance(item, Decimal)])

    record = {"labels": [], "vocabulary": Hiding(["a", Decimal("1")])}
    for call in validators(record, "classification", version):
        with pytest.raises(TypeError, match="^the value at /vocabulary/1 has type decimal.Decimal"):
            call()


@pytest.mark.parametrize("version", VERSIONS)
def test_validators_find_a_surrogate_a_list_subclass_hides(version: str) -> None:
    class Masked(list[Any]):
        def __getitem__(self, index: Any) -> Any:
            return "ok"

    class Empty(list[Any]):
        def __len__(self) -> int:
            return 0

    for kind in (Masked, Empty):
        record: dict[str, Any] = {"labels": [], "vocabulary": kind(["\ud800"])}
        assert is_valid(record, "classification", version) is False
        with pytest.raises(ValidationError, match="unpaired surrogate"):
            validate(record, "classification", version)


@pytest.mark.parametrize("version", VERSIONS)
def test_an_enum_member_whose_value_is_a_bool_gives_its_true_reason(version: str) -> None:
    member = _member(int, 1, True)
    message = "an enum member that is a int but whose value is of type bool, so it has no single JSON form"
    with pytest.raises(TypeError, match=message):
        to_json_data([member])
    for call in every_entry_point({"labels": [], "attributes": {"k": member}}, "classification", version):
        with pytest.raises(TypeError, match=message):
            call()


class Label(Text, Enum):
    CAT = "cat"


def _base_type_cases() -> list[Any]:
    cases: list[Any] = [pytest.param(Label.CAT, f"{Text.__module__}.Text", id="str-subclass")]
    if np is not None:
        for kind, value in ((np.float64, 0.5), (np.int64, 1), (np.str_, "label")):
            member = cast(Any, Enum)("On" + kind.__name__, {"M": value}, type=kind).M
            cases.append(pytest.param(member, f"numpy.{kind.__name__}", id=kind.__name__))
        member = _member(np.float64, 1.5, 0.5)
        cases.append(pytest.param(member, "numpy.float64", id="float64-differs"))
    return cases


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize(("member", "base"), _base_type_cases())
def test_an_enum_member_whose_base_is_not_exactly_str_int_or_float_is_refused_everywhere(
    member: Enum, base: str, version: str
) -> None:
    reason = rf"has type {re.escape(type_name(member))}, an enum member whose base type {re.escape(base)} isn't str, int or float"
    with pytest.raises(TypeError, match="^the value at /k " + reason):
        to_json_data({"k": member})
    for call in every_entry_point({"labels": [{"label": "cat", "score": member}]}, "classification", version):
        with pytest.raises(TypeError, match="^the value at /labels/0/score " + reason):
            call()
    for call in (
        lambda: to_json_data({member: "x"}),
        *every_entry_point({"labels": [{member: "x"}]}, "classification", version),
    ):
        with pytest.raises(TypeError, match=r"^a property name in the object at /(labels/0)? " + reason):
            call()


def test_the_last_resort_message_never_quotes_jsonschema_rs() -> None:
    from oatschema._validation import _not_json

    message = str(_not_json(ValueError("Unsupported type: 'float64'")))
    assert "Unsupported" not in message and "float64" not in message
    assert "oatschema.to_json_data(record)" in message


class Labels(list[Any], Enum):  # type: ignore[misc]
    ONE = [{"label": "cat"}]


class OneLabel(dict[str, Any], Enum):  # type: ignore[misc]
    CAT = {"label": "cat"}


class Words2(tuple[str, ...], Enum):
    PAIR = ("x", "y")


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize(
    ("record", "path", "member", "base"),
    [
        ({"labels": Labels.ONE}, "labels", Labels.ONE, "list"),
        ({"labels": [OneLabel.CAT]}, "labels/0", OneLabel.CAT, "dict"),
        ({"labels": [], "vocabulary": Words2.PAIR}, "vocabulary", Words2.PAIR, "tuple"),
    ],
)
def test_an_enum_member_built_on_a_container_is_refused_everywhere(
    record: Any, path: str, member: Enum, base: str, version: str
) -> None:
    message = (
        rf"^the value at /{path} has type {re.escape(type_name(member))}, "
        rf"an enum member whose base type {base} isn't str, int or float"
    )
    with pytest.raises(TypeError, match=message):
        to_json_data(record)
    for call in every_entry_point(record, "classification", version):
        with pytest.raises(TypeError, match=message):
            call()


@pytest.mark.parametrize("version", VERSIONS)
def test_an_enum_member_whose_value_leads_back_to_itself_is_refused(version: str) -> None:
    class First(str, Enum):
        X = "a"

    class Second(str, Enum):
        Y = "b"

    First.X._value_ = Second.Y
    Second.Y._value_ = First.X
    message = "an enum member whose value leads back to itself, so it has no JSON form"
    for record, path in (({"k": First.X}, "k"), ({"labels": [], "attributes": {"k": First.X}}, "attributes/k")):
        with pytest.raises(TypeError, match=f"^the value at /{path} .*{message}"):
            to_json_data(record)
    for call in every_entry_point({"labels": [], "attributes": {"k": First.X}}, "classification", version):
        with pytest.raises(TypeError, match=message):
            call()


class HidingDeep(dict[str, Any]):
    def items(self) -> Any:
        return [(key, value) for key, value in dict.items(self) if key != "deep"]

    def values(self) -> Any:
        return [value for _, value in self.items()]


class FirstOnly(list[Any]):
    def __iter__(self) -> Any:
        return iter(list(list.__iter__(self))[:1])


def _nested(leaf: Any, depth: int = 300) -> Any:
    for _ in range(depth):
        leaf = {"a": leaf}
    return leaf


def _hiding_and_plain(kind: str) -> tuple[dict[str, Any], dict[str, Any]]:
    if kind == "dict":
        hiding = HidingDeep(ok="x", deep=_nested([1]))
        return (
            {"labels": [{"label": "cat", "score": 2}], "attributes": hiding},
            {"labels": [{"label": "cat", "score": 2}], "attributes": dict(dict.items(hiding))},
        )
    labels = FirstOnly([{"label": "cat"}, {"label": "dog", "attributes": _nested(1.5)}])
    return (
        {"labels": labels, "vocabulary": ["a", "a"]},
        {"labels": list(list.__iter__(labels)), "vocabulary": ["a", "a"]},
    )


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("kind", ["dict", "list"])
def test_a_deep_record_reads_what_a_subclass_holds_not_what_its_methods_say(kind: str, version: str) -> None:
    record, reference = _hiding_and_plain(kind)
    assert is_valid(record, "classification", version) is is_valid(reference, "classification", version) is False
    found = [(error.path, error.keyword) for error in iter_errors(record, "classification", version)]
    expected = [(error.path, error.keyword) for error in iter_errors(reference, "classification", version)]
    assert found == expected and len(found) >= 2
    with pytest.raises(ValidationError) as caught:
        validate(record, "classification", version)
    with pytest.raises(ValidationError) as wanted:
        validate(reference, "classification", version)
    assert caught.value.path == wanted.value.path


class ListMiddle(list[Any], Enum):  # type: ignore[misc]
    X = ("q",)

    def __init__(self, *args: Any) -> None:
        self._value_ = cast(Any, "a")


class DictMiddle(dict[str, Any], Enum):  # type: ignore[misc]
    X = {"q": 1}

    def __init__(self, *args: Any) -> None:
        self._value_ = cast(Any, "a")


def _chained(middle: Enum) -> Any:
    def keep(self: Any, *args: Any) -> None:
        self._value_ = middle

    return cast(Any, Enum)("Outer", {"__init__": keep, "A": "a"}, type=str).A


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("middle", [ListMiddle.X, DictMiddle.X], ids=["list", "dict"])
def test_an_enum_chain_through_a_container_member_is_refused_everywhere(middle: Enum, version: str) -> None:
    member = _chained(middle)
    message = "an enum member whose value is an enum member built on a dict or list, so it has no single JSON form"
    for record in ({"labels": [], "attributes": {"k": member}}, {"labels": [], "attributes": {member: 1}}):
        with pytest.raises(TypeError, match=message):
            to_json_data(record)
        for call in every_entry_point(record, "classification", version):
            with pytest.raises(TypeError, match=message):
                call()


class Plain(Enum):
    X = "a"


def _wrapped(value: Any, depth: int) -> Any:
    for _ in range(depth):
        value = [value]
    return value


def _keywords(record: Any, version: str) -> set[Any]:
    return {error.keyword for error in iter_errors(record, "classification", version)}


@pytest.mark.parametrize("version", VERSIONS)
def test_a_deep_record_reads_a_chained_str_enum_key_as_a_shallow_one_does(version: str) -> None:
    def keep(self: Any, *args: Any) -> None:
        self._value_ = Plain.X

    key = cast(Any, Enum)("Chained", {"__init__": keep, "A": "a"}, type=str).A
    assert to_json_data({key: 1}) == {"a": 1}
    for depth in (5, 300):
        record = {"labels": [], "vocabulary": [_wrapped({key: 1}, depth), _wrapped({"a": 1}, depth)]}
        assert "uniqueItems" in _keywords(record, version), depth


class LyingList(list[Any]):
    def __iter__(self) -> Any:
        return iter([1])

    def __len__(self) -> int:
        return 1

    def __getitem__(self, index: Any) -> Any:
        return 1


class LyingDict(dict[str, Any]):
    def __iter__(self) -> Any:
        return iter([key for key in dict.__iter__(self) if key != "hidden"])

    def keys(self) -> Any:
        return list(iter(self))

    def items(self) -> Any:
        return [(key, dict.__getitem__(self, key)) for key in self]

    def values(self) -> Any:
        return [value for _, value in self.items()]


def _raw_copy(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _raw_copy(item) for key, item in dict.items(value)}
    if isinstance(value, list):
        return [_raw_copy(item) for item in list.__iter__(value)]
    return value


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("depth", [62, 63, 64, 65, 120])
def test_a_deep_record_compares_what_subclasses_hold(depth: int, version: str) -> None:
    lying = _wrapped(LyingList([1, 2]), depth)
    plain = _wrapped([1], depth)
    record = {"labels": [], "vocabulary": [lying, plain, _wrapped(0, 300)]}
    reference = _raw_copy(record)
    assert _keywords(record, version) == _keywords(reference, version)
    assert "uniqueItems" not in _keywords(record, version)


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("depth", [10, 63])
def test_a_deep_record_keeps_a_key_a_dict_subclass_hides(depth: int, version: str) -> None:
    hiding = LyingDict(shown=1, hidden=2, deep=_wrapped(0, 300))
    other = {"shown": 1, "deep": _wrapped(0, 300)}
    record = {"labels": [], "vocabulary": [_wrapped(hiding, depth), _wrapped(other, depth)]}
    reference = _raw_copy(record)
    assert _keywords(record, version) == _keywords(reference, version)
    assert "uniqueItems" not in _keywords(record, version)


class HidesValues(dict[str, Any]):
    def values(self) -> Any:
        return [value for key, value in dict.items(self) if key != "hidden"]

    def __iter__(self) -> Any:
        return iter([key for key in dict.__iter__(self) if key != "hidden"])


class IteratesNothing(list[Any]):
    def __iter__(self) -> Any:
        return iter([])


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize(
    "inner", [HidesValues(shown=1, hidden=[[1]]), IteratesNothing([[1], [2]])], ids=["dict", "list"]
)
def test_a_container_hidden_below_the_stand_in_depth_gets_a_verdict(inner: Any, version: str) -> None:
    record = {"labels": [], "vocabulary": [_wrapped(inner, 70), _wrapped(0, 300)]}
    reference = _raw_copy(record)
    assert is_valid(record, "classification", version) is False
    assert [(error.path, error.keyword) for error in iter_errors(record, "classification", version)] == [
        (error.path, error.keyword) for error in iter_errors(reference, "classification", version)
    ]
