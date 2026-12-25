"""Per-event-loop owners: one value per loop, never shared across loops, never keeping a closed loop alive."""

from __future__ import annotations

import asyncio
import gc
import weakref

from agentflow_core.utils.loop_local import LoopKeyed, LoopLocal


def _in_new_loop(coroutine_factory):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coroutine_factory()), weakref.ref(loop)
    finally:
        loop.close()


def test_loop_local_reuses_its_value_within_a_loop_and_isolates_loops() -> None:
    local: LoopLocal[asyncio.Semaphore] = LoopLocal(lambda: asyncio.Semaphore(2))
    kept: list[asyncio.Semaphore] = []

    async def same_loop() -> bool:
        first = local.get()
        kept.append(first)
        return first is local.get()

    assert _in_new_loop(same_loop)[0]
    assert _in_new_loop(same_loop)[0]
    assert kept[0] is not kept[1]


def test_loop_local_does_not_retain_a_closed_loop() -> None:
    local: LoopLocal[object] = LoopLocal(object)

    async def touch() -> None:
        local.get()

    _result, loop_ref = _in_new_loop(touch)
    gc.collect()

    assert loop_ref() is None


def test_while_used_value_is_rebuilt_once_nothing_holds_it() -> None:
    built: list[int] = []
    local: LoopLocal[asyncio.Semaphore] = LoopLocal(lambda: built.append(1) or asyncio.Semaphore(1), while_used=True)

    async def scenario() -> None:
        held = local.get()
        assert local.get() is held
        del held
        gc.collect()
        local.get()

    _in_new_loop(scenario)

    assert len(built) == 2


def test_loop_keyed_shares_a_live_value_per_key_and_drops_unreferenced_ones() -> None:
    built: list[int] = []
    keyed: LoopKeyed[str, asyncio.Lock] = LoopKeyed(lambda: built.append(1) or asyncio.Lock())

    async def scenario() -> None:
        lock_a = keyed.get("a")
        assert keyed.get("a") is lock_a
        assert keyed.get("b") is not lock_a  # "b" is unreferenced once compared
        del lock_a
        gc.collect()
        keyed.get("a")

    _in_new_loop(scenario)

    assert len(built) == 3  # "a", "b", then "a" again after it was dropped


def test_pop_removes_only_the_running_loops_value():
    values = LoopLocal(object)

    async def _get_pop_get():
        first = values.get()
        assert values.pop() is first
        assert values.pop() is None
        return first, values.get()

    first, second = asyncio.run(_get_pop_get())
    assert first is not second
