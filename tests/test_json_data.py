# SPDX-FileCopyrightText: 2026 The OATS Authors
# SPDX-License-Identifier: Apache-2.0

import copy
import datetime
import json
import os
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
    KEYS_CONVERTIBLE.append(np.str_("k"))


def type_name(value: Any) -> str:
    kind = type(value)
    return kind.__qualname__ if kind.__module__ == "builtins" else f"{kind.__module__}.{kind.__qualname__}"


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
        f"the value at /{place.path} has type {type_name(value)}, which has no exact JSON form; "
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
            f"the value at /{place.path} has type {type_name(value)}, not a JSON type; convert the record with "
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
        f"the value at /{place.path} has type {type_name(value)}, which has no exact JSON form; "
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
            assert str(caught.value).startswith(f"the value at /{path} has type {type_name(value)}")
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
