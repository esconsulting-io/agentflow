"""Contract of the bounded, locked LRU cache that replaces module-level OrderedDict caches."""

from __future__ import annotations

import threading

import pytest

from agentflow_core.utils.local_ttl_cache import MISSING
from agentflow_core.utils.lru_cache import LruCache


def test_count_bound_evicts_least_recently_used_and_reads_refresh_recency() -> None:
    cache: LruCache[str, int] = LruCache(max_weight=2)
    cache.set("a", 1)
    cache.set("b", 2)
    assert cache.get("a") == 1  # "b" is now least recently used
    cache.set("c", 3)

    assert cache.get("b") is MISSING
    assert list(cache) == ["a", "c"]
    assert len(cache) == 2


def test_weight_bound_counts_replacements_once_and_skips_entries_over_budget() -> None:
    cache: LruCache[str, bytes] = LruCache(max_weight=10, weigh=lambda _key, value: len(value))
    cache.set("a", b"1234")
    cache.set("a", b"123456")  # replaces, does not add
    cache.set("b", b"1234")
    assert cache.weight == 10

    cache.set("c", b"12")  # evicts "a", the least recently used
    assert list(cache) == ["b", "c"]
    assert cache.weight == 6

    cache.set("huge", b"x" * 11)
    assert "huge" not in cache
    assert cache.weight == 6


def test_set_over_budget_drops_the_previous_value_for_that_key() -> None:
    cache: LruCache[str, bytes] = LruCache(max_weight=4, weigh=lambda _key, value: len(value))
    cache.set("a", b"12")
    cache.set("a", b"12345")

    assert cache.get("a") is MISSING
    assert cache.weight == 0


def test_delete_and_clear_release_weight() -> None:
    cache: LruCache[str, int] = LruCache(max_weight=3)
    cache.set("a", 1)
    cache.set("b", 2)
    cache.delete("a")
    cache.delete("missing")
    assert cache.weight == 1
    cache.clear()
    assert cache.weight == 0
    assert len(cache) == 0


def test_none_is_a_cached_value() -> None:
    cache: LruCache[str, None] = LruCache(max_weight=1)
    cache.set("a", None)

    assert cache.get("a") is None


def test_rejects_an_empty_budget() -> None:
    with pytest.raises(ValueError, match="max_weight"):
        LruCache(max_weight=0)


def test_concurrent_writers_never_exceed_the_budget() -> None:
    cache: LruCache[int, int] = LruCache(max_weight=50)

    def write(offset: int) -> None:
        for index in range(2_000):
            cache.set(offset * 10_000 + index, index)
            cache.get(offset * 10_000 + index - 1)

    threads = [threading.Thread(target=write, args=(offset,)) for offset in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(cache) == 50
    assert cache.weight == 50


def test_add_stores_only_the_first_value_for_a_key_and_still_bounds_the_cache() -> None:
    cache: LruCache[str, int] = LruCache(max_weight=2)

    assert cache.add("a", 1) is True
    assert cache.add("a", 2) is False
    assert cache.get("a") == 1

    assert cache.add("b", 3) is True
    assert cache.add("a", 4) is False  # refreshes "a", so "b" is now least recently used
    assert cache.add("c", 5) is True
    assert list(cache) == ["a", "c"]
