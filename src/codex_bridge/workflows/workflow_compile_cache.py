"""Bounded reuse for pure workflow schema keys and static jq validation."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Collection
from functools import lru_cache
from typing import Any

import jq

_JQ_MODULE_REFERENCE_CANDIDATE = re.compile(r"\b(?:import|include|module)\b")


def strict_json_value_cache_key(value: Any) -> str | None:
    """Return order-preserving JSON only for exact JSON-compatible values."""
    active_containers: set[int] = set()

    def is_strict_json_value(item: Any) -> bool:
        item_type = type(item)
        if item is None or item_type in {str, bool, int}:
            return True
        if item_type is float:
            return math.isfinite(item)
        if item_type is list or item_type is dict:
            identity = id(item)
            if identity in active_containers:
                return False
            active_containers.add(identity)
            try:
                if item_type is list:
                    return all(is_strict_json_value(child) for child in item)
                return all(
                    type(key) is str and is_strict_json_value(child) for key, child in item.items()
                )
            finally:
                active_containers.remove(identity)
        return False

    try:
        if not is_strict_json_value(value):
            return None
        return json.dumps(
            value,
            ensure_ascii=True,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=False,
        )
    except (OverflowError, RecursionError, TypeError, ValueError):
        return None


def has_jq_module_reference_candidate(text: str) -> bool:
    """Conservatively detect jq module syntax that can depend on external files."""
    return _JQ_MODULE_REFERENCE_CANDIDATE.search(text) is not None


def compile_static_jq_expression(expression: str, variable_names: Collection[str]) -> None:
    """Validate a static jq expression, reusing successful local compilations."""
    names = tuple(sorted(variable_names))
    if has_jq_module_reference_candidate(expression):
        jq.compile(expression, args={name: None for name in variable_names})
        return
    _compile_static_jq_cached(expression, names)


@lru_cache(maxsize=1024)
def _compile_static_jq_cached(expression: str, variable_names: tuple[str, ...]) -> None:
    jq.compile(expression, args={name: None for name in variable_names})
