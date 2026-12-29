"""The JSON text of a tool result: same data as json.dumps, short lists on one line."""

import json
from datetime import datetime

import pytest

from argus.core.json_text import json_text, nested_length


@pytest.mark.parametrize("value", [
    {}, [], {"a": {}, "b": [], "c": None}, [[]], [{}], {"a": [1, 2.5, None, True, "x"]},
    {"rows": [["2030-01-01T00:00:00Z", 1.5], ["2030-01-01T00:00:01Z", -2e-9]]},
    {"text": 'quote " newline \n bracket ] è — \u2028', "nested": [{"deep": [{"er": [1]}]}]},
    {"mixed": [1, [2, 3], {"four": 4}]},
])
def test_the_data_are_the_same(value):
    assert json.loads(json_text(value)) == value


def test_a_row_takes_one_line():
    text = json_text({"points": [["t1", 1, 2, 3], ["t2", 4, 5, 6]]})
    assert text == '{\n  "points": [\n    ["t1", 1, 2, 3],\n    ["t2", 4, 5, 6]\n  ]\n}'


def test_other_types_go_through_default_and_nan_is_refused():
    assert json_text({"at": datetime(2030, 1, 1)}, default=lambda v: v.isoformat()) == '{\n  "at": "2030-01-01T00:00:00"\n}'
    with pytest.raises(ValueError):
        json_text({"a": float("nan")})


@pytest.mark.parametrize("value", [{"a": 1, "b": {"c": ["x", "\u00e8"]}}, {"rows": [[1, 2], [3, 4]]}, {}])
def test_nested_length_is_what_one_more_value_adds(value):
    def text(n):
        return json_text({"list": [{"lines": [value] * n}]})

    assert len(text(3)) - len(text(2)) == nested_length(value, 4)
