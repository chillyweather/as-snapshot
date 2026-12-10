"""Caches that keep their results within a stated number of bytes (#1341).

A cache bounded by a count of entries is bounded in memory only when each
entry is: a page cache whose result grows faster than its page, such as the
rows of a page that nests its elements, keeps far more per entry than the
page itself. These caches weigh what an entry keeps, its arguments and its
result, when they make it, and keep it only within their budget.
"""

from __future__ import annotations

import gc
import sys
import threading
import types
from collections import OrderedDict
from collections.abc import Callable
from functools import update_wrapper
from typing import Any
from typing import Generic
from typing import NamedTuple
from typing import ParamSpec
from typing import TypeVar

# Code and classes are shared by the whole process, not kept by one entry.
_NOT_DATA = (type, types.ModuleType, types.FunctionType, types.BuiltinFunctionType, types.MethodType, types.CodeType)

_P = ParamSpec("_P")
_R = TypeVar("_R")


def size_of(*roots: object) -> int:
    """The bytes of *roots* and of every object they reach, each counted once; code and classes are not counted.

    A dictionary's keys are walked as well as its values: the collector
    reports only the values of a dictionary whose keys are all strings.
    """
    seen: set[int] = set()
    total = 0
    stack = list(roots)
    while stack:
        item = stack.pop()
        if id(item) in seen or isinstance(item, _NOT_DATA):
            continue
        seen.add(id(item))
        total += sys.getsizeof(item)
        if isinstance(item, dict):
            stack.extend(item)
        stack.extend(gc.get_referents(item))
    return total


class CacheInfo(NamedTuple):
    hits: int
    misses: int
    maxsize: int
    currsize: int
    kept_bytes: int
    budget: int


class _KeptWithin(Generic[_P, _R]):
    """*function*'s results for its last *maxsize* argument tuples, within *budget* bytes."""

    def __init__(self, function: Callable[_P, _R], budget: int, maxsize: int) -> None:
        self.__wrapped__ = function
        self.budget = budget
        self._maxsize = maxsize
        self._entries: OrderedDict[tuple[Any, ...], tuple[_R, int]] = OrderedDict()
        self._kept_bytes = 0
        self._hits = 0
        self._misses = 0
        self._lock = threading.Lock()
        update_wrapper(self, function)

    def __call__(self, *args: _P.args, **kwargs: _P.kwargs) -> _R:
        key = (args, tuple(sorted(kwargs.items())))
        with self._lock:
            kept = self._entries.get(key)
            if kept is not None:
                self._entries.move_to_end(key)
                self._hits += 1
                return kept[0]
            self._misses += 1
        result = self.__wrapped__(*args, **kwargs)
        weight = size_of(key, result)
        if weight > self.budget:
            return result
        with self._lock:
            if key not in self._entries:
                self._entries[key] = (result, weight)
                self._kept_bytes += weight
            while len(self._entries) > self._maxsize or self._kept_bytes > self.budget:
                _key, (_result, dropped) = self._entries.popitem(last=False)
                self._kept_bytes -= dropped
        return result

    def cache_info(self) -> CacheInfo:
        with self._lock:
            return CacheInfo(self._hits, self._misses, self._maxsize, len(self._entries), self._kept_bytes, self.budget)

    def cache_clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._kept_bytes = 0
            self._hits = 0
            self._misses = 0


def kept_within(budget: int, maxsize: int) -> Callable[[Callable[_P, _R]], _KeptWithin[_P, _R]]:
    """Keep a function's results for its last *maxsize* calls, least recent out first, in *budget* bytes at most.

    What an entry keeps is weighed once, when it is made: its arguments and
    its result, so a result must not change after it is returned. A result
    heavier than the whole budget is returned and not kept. Equal arguments
    share an entry, as with ``functools.lru_cache``; an exception is not kept.
    """

    def decorate(function: Callable[_P, _R]) -> _KeptWithin[_P, _R]:
        return _KeptWithin(function, budget, maxsize)

    return decorate
