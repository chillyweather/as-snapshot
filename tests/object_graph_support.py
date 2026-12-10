"""What a cache keeps, measured by the tests independently of ``autoscout.kept_within.size_of`` (#1341).

The product's walker asks the garbage collector for what an object refers
to. This one takes a container's contents by iterating it, so a reference
one of them misses (the collector reports only the values of a dictionary
whose keys are all strings) shows as a difference between the two.
"""

from __future__ import annotations

import gc
import sys
import types
from collections.abc import Iterator
from typing import Any

# Code and classes are shared by the whole process, not kept by one entry.
_NOT_DATA = (type, types.ModuleType, types.FunctionType, types.BuiltinFunctionType, types.MethodType, types.CodeType)
_LEAVES = (str, bytes, int, float, complex, bool, type(None))


def _contents(item: Any) -> list[Any]:
    if isinstance(item, _LEAVES):
        return []
    if isinstance(item, dict):
        found = [*item.keys(), *item.values()]
    elif isinstance(item, list | tuple | set | frozenset):
        found = list(item)
    else:
        found = []
    # Everything else, and what a container's subclass adds (its attributes).
    return found + gc.get_referents(item)


def objects_reached(*roots: Any) -> Iterator[Any]:
    """Each object *roots* reach, once; code and classes are not followed."""
    seen: set[int] = set()
    stack = list(roots)
    while stack:
        item = stack.pop()
        if id(item) in seen or isinstance(item, _NOT_DATA):
            continue
        seen.add(id(item))
        yield item
        stack.extend(_contents(item))


def size_of_graph(*roots: Any) -> int:
    """The bytes of *roots* and every object they reach, each once; code and classes are not counted."""
    return sum(sys.getsizeof(item) for item in objects_reached(*roots))


def strings_reached(*roots: Any) -> list[str]:
    """Each string and each bytes object *roots* reach, bytes read as Latin-1 so no byte is lost."""
    return [
        item if isinstance(item, str) else item.decode("latin-1")
        for item in objects_reached(*roots)
        if isinstance(item, str | bytes)
    ]
