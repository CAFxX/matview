"""Recursive freeze/thaw helpers for immutable compiled plan data."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any


def deep_freeze(value: Any) -> Any:
    """Return a recursively immutable, detached representation of *value*.

    Mappings become read-only ``MappingProxyType`` views over fresh dicts,
    lists/tuples become tuples and sets become frozensets; other values
    (scalars, frozen dataclasses) are returned unchanged."""
    if isinstance(value, Mapping):
        return MappingProxyType({key: deep_freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(deep_freeze(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(deep_freeze(item) for item in value)
    return value


def deep_thaw(value: Any) -> Any:
    """Return a recursively detached, JSON-friendly copy of frozen data.

    Sets become lists sorted by ``repr`` so serialized output is
    deterministic across processes (string hashing is randomized)."""
    if isinstance(value, Mapping):
        return {key: deep_thaw(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [deep_thaw(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted((deep_thaw(item) for item in value), key=repr)
    return value
