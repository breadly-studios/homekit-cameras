"""The four things HAP-python uses from orjson, on top of the standard library.

Every published orjson has unfixed memory errors (PYSEC-2026-4403 to 4406),
so pyproject.toml leaves it out and HAP-python finds this module instead.
Delete both when a fixed orjson is out.
"""

import json
import math
import sys
from types import ModuleType
from typing import Any

OPT_SORT_KEYS = 1


def _finite(value: Any) -> Any:
    """Replace the numbers that JSON does not have, as orjson does."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {key: _finite(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_finite(item) for item in value]
    return value


def _number(text: str) -> float:
    if not math.isfinite(number := float(text)):
        raise json.JSONDecodeError("The number is too large", text, 0)
    return number


def _refuse(text: str) -> None:
    raise json.JSONDecodeError("JSON has no such number", text, 0)


def dumps(value: Any, option: int = 0) -> bytes:
    text = json.dumps(
        _finite(value),
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=bool(option & OPT_SORT_KEYS),
    )
    return text.encode()


def loads(data: bytes | str) -> Any:
    return json.loads(data, parse_float=_number, parse_constant=_refuse)


def install() -> None:
    """Make `import orjson` give this module; call it before importing pyhap."""
    module = ModuleType("orjson")
    module.__dict__.update(
        dumps=dumps, loads=loads, OPT_SORT_KEYS=OPT_SORT_KEYS, JSONDecodeError=json.JSONDecodeError
    )
    sys.modules["orjson"] = module
