"""Unit tests for ``framework.utils.local_ttl_cache.TtlLruCache``.

This is the one implementation of TTL + LRU bookkeeping the whole codebase
uses, so the bugs it must not have are the ones every hand-rolled copy could:
serving an expired entry, growing past its bound, evicting the wrong entry, and
confusing a cached ``None`` with a miss.
"""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace

import pytest

from framework.utils import local_ttl_cache as local_ttl_cache_module
from framework.utils.local_ttl_cache import MISSING, TtlLruCache

pytestmark = pytest.mark.unit


@pytest.fixture()
def _monotonic_clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    now = 0.0

    def monotonic() -> float:
        return now

    def advance(seconds: float) -> None:
        nonlocal now
        now += seconds

    monkeypatch.setattr(local_ttl_cache_module, "time", SimpleNamespace(monotonic=monotonic))
    return advance


def test_ttl_expiry(_monotonic_clock: Callable[[float], None]):
    cache: TtlLruCache[str, int] = TtlLruCache(max_entries=3, ttl_seconds=0.05)
    cache.set("a", 1)
    assert cache.get("a") == 1
    _monotonic_clock(0.08)
    assert cache.get("a") is MISSING


def test_reading_an_entry_does_not_extend_its_ttl(_monotonic_clock: Callable[[float], None]):
    """The advertised staleness window has to be the real one."""
    cache: TtlLruCache[str, int] = TtlLruCache(max_entries=3, ttl_seconds=1.0)
    cache.set("a", 1)
    _monotonic_clock(0.6)
    assert cache.get("a") == 1
    _monotonic_clock(0.6)
    assert cache.get("a") is MISSING


def test_the_ttl_window_is_half_open(_monotonic_clock: Callable[[float], None]):
    """Live below the TTL, expired exactly at it.

    Pinned because five caches were consolidated onto this class and two of
    them had disagreed about the boundary.
    """
    cache: TtlLruCache[str, int] = TtlLruCache(max_entries=3, ttl_seconds=10.0)
    cache.set("a", 1)
    _monotonic_clock(9.999)
    assert cache.get("a") == 1
    _monotonic_clock(0.001)
    assert cache.get("a") is MISSING


def test_lru_eviction():
    cache: TtlLruCache[str, int] = TtlLruCache(max_entries=3, ttl_seconds=60)
    cache.set("a", 1)
    cache.set("b", 2)
    cache.set("c", 3)
    cache.get("a")  # bump 'a' to most-recent
    cache.set("d", 4)  # evicts oldest → 'b'
    assert cache.get("a") == 1
    assert cache.get("b") is MISSING
    assert cache.get("c") == 3
    assert cache.get("d") == 4


def test_capacity_is_never_exceeded():
    cache: TtlLruCache[int, int] = TtlLruCache(max_entries=3, ttl_seconds=60)
    for index in range(50):
        cache.set(index, index)
        assert len(cache) <= 3
    assert list(cache) == [47, 48, 49]


def test_overwrite_updates_value_and_position():
    cache: TtlLruCache[str, int] = TtlLruCache(max_entries=3, ttl_seconds=60)
    cache.set("a", 1)
    cache.set("b", 2)
    cache.set("c", 3)
    cache.set("a", 99)
    cache.set("d", 4)
    assert cache.get("a") == 99
    assert cache.get("b") is MISSING


def test_a_cached_none_is_a_hit_not_a_miss():
    """``None`` is a real answer for the budget caches ("inherits default")."""
    cache: TtlLruCache[str, float | None] = TtlLruCache(max_entries=3, ttl_seconds=60)
    cache.set("tenant-a", None)
    assert cache.get("tenant-a") is None
    assert cache.get("tenant-b") is MISSING


def test_delete_where_drops_only_matching_keys():
    cache: TtlLruCache[tuple[str, str], int] = TtlLruCache(max_entries=10, ttl_seconds=60)
    cache.set(("tenant-a", "agent-1"), 1)
    cache.set(("tenant-a", "agent-2"), 2)
    cache.set(("tenant-b", "agent-1"), 3)

    cache.delete_where(lambda key: key[0] == "tenant-a")

    assert list(cache) == [("tenant-b", "agent-1")]


def test_membership_respects_ttl_without_touching_lru(_monotonic_clock: Callable[[float], None]):
    cache: TtlLruCache[str, int] = TtlLruCache(max_entries=3, ttl_seconds=1.0)
    cache.set("a", 1)
    cache.set("b", 2)

    assert "a" in cache
    # A membership test must not have promoted 'a' past 'b'.
    assert list(cache) == ["a", "b"]

    _monotonic_clock(2.0)
    assert "a" not in cache


def test_clear_and_delete():
    cache: TtlLruCache[str, int] = TtlLruCache(max_entries=3, ttl_seconds=60)
    cache.set("a", 1)
    cache.set("b", 2)
    cache.delete("a")
    cache.delete("absent")
    assert list(cache) == ["b"]
    cache.clear()
    assert len(cache) == 0


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"max_entries": 0, "ttl_seconds": 1.0}, "max_entries must be at least 1"),
        ({"max_entries": 1, "ttl_seconds": 0}, "ttl_seconds must be positive"),
    ],
)
def test_degenerate_bounds_are_rejected(kwargs: dict[str, float], message: str):
    """A zero bound would make the cache a no-op that still looks like a cache."""
    with pytest.raises(ValueError, match=message):
        TtlLruCache(**kwargs)  # type: ignore[arg-type]
