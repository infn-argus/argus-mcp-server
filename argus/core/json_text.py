"""The JSON text of a tool result."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any


def json_text(value: Any, default: Callable[[Any], Any] | None = None) -> str:
    """``json.dumps(value, indent=2)`` with every list of plain values on one line.

    A trend is a list of [time, value] rows: with one number per line, half of its text was indentation. The
    data are the same, only the white space differs.
    """
    plain = json.loads(json.dumps(value, default=default, allow_nan=False))
    return _write(plain, "\n")


def nested_length(value: Any, depth: int) -> int:
    """The characters ``value`` takes in ``json_text`` when it is ``depth`` levels down, with its separator."""
    text = json_text(value)
    return len(text) + 2 * depth * (text.count("\n") + 1) + 2


def _write(value: Any, newline: str) -> str:
    inner = newline + "  "
    if isinstance(value, dict) and value:
        items = (f"{json.dumps(k)}: {_write(v, inner)}" for k, v in value.items())
        return "{" + inner + ("," + inner).join(items) + newline + "}"
    if isinstance(value, list) and any(isinstance(v, (dict, list)) for v in value):
        return "[" + inner + ("," + inner).join(_write(v, inner) for v in value) + newline + "]"
    return json.dumps(value)
