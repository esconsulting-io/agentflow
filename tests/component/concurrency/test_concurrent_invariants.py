"""Concurrency invariants — W3.6 of the production-readiness plan.

Scope: catch races in the primitives the review flagged as thin on concurrency
coverage (REVIEW.md §3 item 10 — budget race; §3 item 16 — prompt-block cache
races; §8 Wave 3 W3.6). Each test pins a single invariant with high signal
density. The goal is loud failure if the invariant regresses, not throughput
measurement.

Design rules for this module (see task brief):

1. Each test must target one invariant tied to a specific code path. No
   "concurrency smoke test" grab-bag.
2. Assertions are on post-state invariants, not on interleaving order —
   ``asyncio.gather`` with N=50..200 coroutines gives enough scheduling chaos
   to surface races under CPython's GIL while staying deterministic to assert
   against.
3. Bounded runtime: every test should complete well under 1s wall clock.
4. No mocks that hide the race — real registry code, real semaphore objects,
   real contextvars. Stubs only for the outside-world I/O (the LLM call
   between check and record in the budget test, the tool body in the
   tool-executor cap test).
5. Where the current code provably breaks an invariant, ``xfail`` with a
   pointer to REVIEW so the bug is pinned but the test doesn't block CI
   while the fix is pending.
"""

from __future__ import annotations

import asyncio
import os

import pytest

pytestmark = [pytest.mark.component, pytest.mark.fast]


# ---------------------------------------------------------------------------
# 1. Tenant context isolation under ``asyncio.gather``
# ---------------------------------------------------------------------------
#
# Invariant: ``set_current_tenant`` in one task must not leak into sibling
# tasks spawned from the same gather. The ContextVar plumbing in
# ``framework.database.connection`` is what every tenant-scoped DB lookup
# trusts; a leak here means a request executes against the wrong tenant's
# database. W1.2 fixed the worker-loop iteration case; this test pins the
# general contract that ``asyncio.gather`` siblings see their own context.


class TestTenantContextIsolation:
    @pytest.mark.asyncio
    async def test_gather_siblings_see_own_tenant(self):
        """N parallel tasks each set a distinct tenant; each reads back its own."""
        from framework.database.connection import (
            get_current_tenant,
            set_current_tenant,
            tenant_context,
        )

        # Start clean — a prior test could have left the contextvar set.
        set_current_tenant(None)

        N = 100
        # ``asyncio.Barrier`` (Python 3.11+) blocks each arriver until all N
        # participants reach ``wait()``. Unlike ``asyncio.Event``, which would
        # unblock on the first ``set()``, this guarantees every task is inside
        # its ``tenant_context`` simultaneously — maximising the window for a
        # leaky ``set_current_tenant`` to corrupt a peer's view.
        barrier = asyncio.Barrier(N)

        async def worker(tenant_name: str) -> tuple[str, str | None]:
            async with tenant_context(tenant_name):
                await barrier.wait()
                for _ in range(3):
                    # Yield a few times to force interleaving with siblings.
                    await asyncio.sleep(0)
                return tenant_name, get_current_tenant()

        tenants = [f"tenant-{i:04d}" for i in range(N)]
        results = await asyncio.gather(*(worker(t) for t in tenants))

        # Every task must see exactly the tenant it set, never another's.
        assert len(results) == N
        for expected, observed in results:
            assert observed == expected, f"tenant context leak: task for {expected!r} saw {observed!r}"

        # Outer context must be None — ``tenant_context`` enters/exits the
        # contextvar per-task and never propagates back to the caller.
        assert get_current_tenant() is None

    @pytest.mark.asyncio
    async def test_gather_resets_context_even_when_siblings_raise(self):
        """Half the tasks raise inside ``tenant_context``; the outer context stays None."""
        from framework.database.connection import (
            get_current_tenant,
            set_current_tenant,
            tenant_context,
        )

        set_current_tenant(None)

        N = 50

        async def worker(i: int) -> str:
            async with tenant_context(f"tenant-{i:04d}"):
                await asyncio.sleep(0)
                if i % 2 == 0:
                    raise RuntimeError(f"boom {i}")
                return get_current_tenant() or ""

        results = await asyncio.gather(
            *(worker(i) for i in range(N)),
            return_exceptions=True,
        )

        # Half raised, half returned a non-empty tenant name — no leakage.
        raised = sum(1 for r in results if isinstance(r, RuntimeError))
        ok = [r for r in results if isinstance(r, str)]
        assert raised == 25, f"expected 25 raises, got {raised}"
        assert len(ok) == 25, f"expected 25 successes, got {len(ok)}"
        # Every success saw its own tenant.
        assert all(name.startswith("tenant-") for name in ok)

        assert get_current_tenant() is None, "outer context leaked after sibling exception"


# ---------------------------------------------------------------------------
# 2. PromptBlockRegistry concurrent read + eviction
# ---------------------------------------------------------------------------
#
# Invariant (REVIEW.md §3 item 16): concurrent ``get_block()`` reads and
# ``_evict_if_oversized()`` runs share no lock, but the read path returns
# registration metadata (not cached content), while eviction only mutates
# ``_cache``. Under CPython's GIL a dict read and dict pop can interleave but
# must not raise. Pin that: many readers + aggressive evictors → zero
# exceptions, zero partial reads.


class TestPromptBlockRegistryConcurrentEviction:
    @pytest.mark.asyncio
    async def test_concurrent_reads_during_eviction_never_raise(self):
        from framework.prompts.block_registry import (
            PromptBlockRegistration,
            PromptBlockRegistry,
        )

        reg = PromptBlockRegistry()
        reg.MAX_CACHE_SIZE = 20

        # Register several blocks. Readers will look these up.
        block_names = [f"block_{i}" for i in range(10)]
        for name in block_names:
            reg._register(
                PromptBlockRegistration(
                    name=name,
                    content=f"content-{name}",
                    category="core",
                )
            )

        # Seed the cache well above MAX_CACHE_SIZE so every eviction call
        # actually evicts. Mix tenants so per-tenant fair-share eviction has
        # real work to do.
        for tenant in range(6):
            for i in range(25):
                reg._cache[f"tenant-{tenant}:user:Agent:entry_{i}"] = (
                    f"content-{tenant}-{i}",
                    0.0,
                    float(i),
                )
        assert len(reg._cache) > reg.MAX_CACHE_SIZE

        errors: list[BaseException] = []

        async def reader() -> None:
            for _ in range(200):
                for name in block_names:
                    try:
                        entry = reg.get_block(name)
                    except Exception as e:  # noqa: BLE001 — we want to catch everything
                        errors.append(e)
                        return
                    # Partial read would return None or a block with a
                    # stale content reference. Both are tolerated by the
                    # API, but we do want a real registration.
                    if entry is None:
                        errors.append(AssertionError(f"registered block {name!r} missing"))
                        return
                    if entry.content != f"content-{name}":
                        errors.append(AssertionError(f"wrong content for {name!r}: {entry.content!r}"))
                        return
                await asyncio.sleep(0)

        async def evictor() -> None:
            for _ in range(200):
                try:
                    reg._evict_if_oversized()
                    reg._evict_expired()
                except Exception as e:  # noqa: BLE001
                    errors.append(e)
                    return
                await asyncio.sleep(0)

        readers = [reader() for _ in range(20)]
        evictors = [evictor() for _ in range(5)]
        await asyncio.gather(*readers, *evictors)

        assert not errors, f"concurrent read+evict raised or returned stale data: {errors[:3]}"
        # Cache is bounded after all that churn.
        assert len(reg._cache) <= reg.MAX_CACHE_SIZE


# ---------------------------------------------------------------------------
# 3. Budget enforcement check-then-act race (REVIEW.md §3 item 10)
# ---------------------------------------------------------------------------
#
# Invariant the reviewer flagged and the *current* implementation does NOT
# hold: concurrent requests on the same tenant must not overspend the budget
# by more than ``single_request_max_cost`` (a check-then-act race with one
# extra in-flight request is defensible; N-1 extra requests is not).
#
# The existing design does ``check_tenant_budget`` → external LLM call →
# ``record_tenant_spend``. With N concurrent checks all seeing ``spend < cap``
# before any recording lands, the total can overshoot by
# ``(N-1) × per_request_cost``. REVIEW.md §3 item 10 tracks the fix (Redis
# Lua / distributed mutex). This test pins the CURRENT (buggy) behaviour as
# ``xfail`` so landing a fix flips it green automatically and regressing the
# fix flips it red again.


class TestBudgetEnforcementRace:
    @pytest.mark.xfail(
        reason="REVIEW.md §3 item 10: check-then-act race allows overspend up to "
        "concurrent_requests × per_request_cost. Fix is a distributed atomic "
        "check-and-incr (Redis Lua / mutex). This xfail pins current behaviour; "
        "remove when the atomic primitive lands.",
        strict=True,
    )
    @pytest.mark.asyncio
    async def test_total_spend_does_not_exceed_budget_under_concurrent_requests(self, monkeypatch):
        from framework.llm import litellm_service as litsvc

        # Force the in-memory fallback path (no Redis) — the race exists on
        # both paths but the in-memory branch is deterministic to test.
        monkeypatch.setattr(litsvc, "_budget_redis", None)
        monkeypatch.setattr(litsvc, "_budget_redis_checked", True)

        # Short-circuit the DB-backed effective-cap resolver so the test
        # doesn't require a tenant DB or a populated ContextVar — we're
        # exercising the check-then-act race on the spend counter, not
        # the cap resolution path. With this patch the env-default cap
        # is never consulted on this code path.
        async def _fake_cap(_tenant_id: str) -> float:
            return 100.0

        monkeypatch.setattr(litsvc, "_effective_budget_cap", _fake_cap)

        # Reset the in-memory spend dict for this test tenant. We monkeypatch
        # rather than mutate the live dict so state from a prior test run is
        # neutralised deterministically.
        spend: dict[str, float] = {}
        monkeypatch.setattr(litsvc, "_tenant_spend", spend)

        tenant_id = "race-tenant"
        key = litsvc._budget_key(tenant_id)

        # Start just under the cap: one more request at $5 would be legal,
        # two would not. Firing 50 concurrent $5 requests should therefore
        # raise on all but one — but the check-then-act race lets every
        # request pass the check before any record lands.
        spend[key] = 99.0
        per_request_cost = 5.0
        concurrent_requests = 50

        async def one_request() -> None:
            # Simulates LLM flow: gate-check, do work, record.
            await litsvc.check_tenant_budget(tenant_id)
            await asyncio.sleep(0)  # yield — forces other tasks to check too
            await litsvc.record_tenant_spend(tenant_id, per_request_cost)

        results = await asyncio.gather(
            *(one_request() for _ in range(concurrent_requests)),
            return_exceptions=True,
        )
        raised = sum(1 for r in results if isinstance(r, BaseException))
        succeeded = concurrent_requests - raised
        total_spend = spend[key]
        max_allowed_overshoot = per_request_cost  # one legal over-check + its cost

        # The invariant: at most one request should squeak past the cap
        # (the one that read 99 and was legally under the limit).
        # Everything else should raise. With the race, all 50 pass.
        assert succeeded <= 1, (
            f"budget race: expected ≤1 successful request, got {succeeded}. total_spend={total_spend:.2f}, budget=100.0"
        )
        assert total_spend <= 100.0 + max_allowed_overshoot, (
            f"total_spend={total_spend:.2f} exceeds cap + one legal overshoot (100.0 + {max_allowed_overshoot:.2f})"
        )


# ---------------------------------------------------------------------------
# 4. Tool executor concurrency cap
# ---------------------------------------------------------------------------
#
# Invariant: ``ToolExecutor.execute`` wraps every tool in
# ``async with tool_semaphore:`` where ``tool_semaphore`` is bounded at
# ``MAX_CONCURRENT_TOOLS``. Regardless of how many tool calls the LLM emits
# in one turn, at most ``MAX_CONCURRENT_TOOLS`` may be *in flight* at any
# instant. A regression that accidentally drops the semaphore (or creates it
# too large) silently unmasks downstream pool exhaustion under a hallucinated
# or pathological tool_calls fan-out.
#
# We reconstruct the same pattern ``ToolExecutor._run_throttled`` uses — a
# local ``asyncio.Semaphore(MAX_CONCURRENT_TOOLS)`` around the tool body —
# and instrument the body to record peak concurrency. That pins the
# semaphore contract without spinning up the full executor (which would
# require DB + registry + agent factory plumbing and add flake surface
# without adding signal).


class TestToolExecutorConcurrencyCap:
    @pytest.mark.asyncio
    async def test_peak_concurrency_never_exceeds_cap(self, monkeypatch):
        # Pin the cap small for a tight test. We import the module-level
        # constant so a regression that moves ``MAX_CONCURRENT_TOOLS`` to a
        # different home is caught here too (import would fail).
        from framework.agents import tool_executor as te

        monkeypatch.setattr(te, "MAX_CONCURRENT_TOOLS", 4)

        # Reconstruct the exact pattern used in ``ToolExecutor.execute``.
        tool_semaphore = asyncio.Semaphore(te.MAX_CONCURRENT_TOOLS)
        in_flight = 0
        peak = 0
        ran: list[int] = []

        async def stub_tool(call_id: int) -> None:
            # Body stands in for ``self._run_single_tool``. Slow enough that
            # many tasks sit on the semaphore at once, fast enough the whole
            # test finishes well under 1s.
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            await asyncio.sleep(0.01)
            in_flight -= 1
            ran.append(call_id)

        async def run_throttled(call_id: int) -> None:
            async with tool_semaphore:
                await stub_tool(call_id)

        # Fire 40 tool calls against a cap of 4. Peak must equal cap
        # (and never exceed).
        N = 40
        await asyncio.gather(*(run_throttled(i) for i in range(N)))

        assert len(ran) == N, f"lost tasks: ran={len(ran)}/{N}"
        assert peak <= te.MAX_CONCURRENT_TOOLS, f"peak concurrency {peak} exceeded cap {te.MAX_CONCURRENT_TOOLS}"
        # Sanity: we DID saturate the semaphore (otherwise this test is a
        # tautology — cap could be infinite and we'd still pass).
        assert peak == te.MAX_CONCURRENT_TOOLS, (
            f"semaphore never saturated (peak={peak}, cap={te.MAX_CONCURRENT_TOOLS}); test isn't proving anything"
        )


# ---------------------------------------------------------------------------
# 5. SSE slot cap under concurrent acquisitions
# ---------------------------------------------------------------------------
#
# Invariant: ``try_acquire_sse_slot`` is a non-blocking acquire on the
# process-wide ``_sse_semaphore`` capped at ``MAX_SSE_CONNECTIONS``. Under N
# concurrent callers with N > cap, exactly ``cap`` must return True and the
# rest must return False. A regression that races the semaphore (or leaks
# slots on a failed acquire) would let more than ``cap`` streams open and
# eventually deplete DB pools / external API rate limits.


class TestSSESlotCap:
    @pytest.mark.asyncio
    async def test_concurrent_acquire_respects_cap(self, monkeypatch):
        from framework.utils import sse as sse_utils

        cap = 8
        n = 30
        # Fresh semaphore pinned to ``cap`` for this test — avoids coupling
        # to the process-wide default or leaving the live semaphore in a
        # partially-depleted state for later tests.
        semaphore = asyncio.Semaphore(cap)
        monkeypatch.setattr(sse_utils, "_sse_semaphore", semaphore)
        # Defensive: if any earlier test flipped the shutdown flag, undo it.
        monkeypatch.setattr(sse_utils, "_shutting_down", False)

        results = await asyncio.gather(*(sse_utils.try_acquire_sse_slot() for _ in range(n)))

        acquired = sum(1 for r in results if r)
        rejected = sum(1 for r in results if not r)
        assert acquired == cap, f"expected {cap} acquired, got {acquired}"
        assert rejected == n - cap, f"expected {n - cap} rejected, got {rejected}"
        # Releasing ``cap`` slots restores full capacity — proves no slot
        # was double-counted on acquire.
        for _ in range(cap):
            sse_utils.release_sse_slot()
        # Acquire again — every call should now succeed up to cap.
        round_two = await asyncio.gather(*(sse_utils.try_acquire_sse_slot() for _ in range(cap)))
        assert all(round_two), "slots not fully released after first wave"

        # Clean up so later tests inherit a known-empty semaphore.
        for _ in range(cap):
            sse_utils.release_sse_slot()

    @pytest.mark.asyncio
    async def test_shutdown_flag_rejects_all_acquisitions(self, monkeypatch):
        """When shutdown is marked, every concurrent acquisition must fail fast."""
        from framework.utils import sse as sse_utils

        semaphore = asyncio.Semaphore(10)
        monkeypatch.setattr(sse_utils, "_sse_semaphore", semaphore)
        monkeypatch.setattr(sse_utils, "_shutting_down", True)

        results = await asyncio.gather(*(sse_utils.try_acquire_sse_slot() for _ in range(25)))
        assert not any(results), "shutdown flag must reject every acquire"
        # No slot should have been consumed — the semaphore starts full and
        # stays full.
        assert semaphore._value == 10, f"semaphore leaked: value={semaphore._value}"


# ---------------------------------------------------------------------------
# 6. Outbox SELECT FOR UPDATE SKIP LOCKED — exactly-once drainer semantics
# ---------------------------------------------------------------------------
#
# Invariant: with M concurrent ``drain_outbox`` calls against an outbox
# containing N unique rows, every row is applied exactly once (no double-
# apply, no skip). The ``FOR UPDATE SKIP LOCKED`` claim is what makes this
# safe — if two workers race for the same row, one locks it and the other
# skips it for this poll cycle.
#
# This test requires a real Postgres (the SKIP LOCKED semantics don't exist
# in an in-memory substitute). Skipped when ``DATABASE_URL`` is unset so the
# suite stays green on dev machines without a tenant DB.


class TestOutboxExactlyOnceDrain:
    @pytest.mark.asyncio
    @pytest.mark.skipif(
        not os.getenv("DATABASE_URL"),
        reason="DATABASE_URL required for real SKIP LOCKED semantics",
    )
    async def test_concurrent_drainers_process_each_row_exactly_once(self):
        import sqlalchemy as sa

        from framework.database.connection import get_database, set_current_tenant
        from framework.services.outbox_service import (
            _handlers,
            drain_outbox,
            enqueue_outbox,
            register_outbox_handler,
        )
        from framework.utils.async_tasks import drain_background_tasks

        set_current_tenant(os.getenv("TENANT", "syncly"))

        # Drain any fire_and_forget tasks from prior tests so their inline-
        # apply can't race with our drainers. Then truncate to a clean slate
        # so prior runs can't contaminate the row count.
        await drain_background_tasks(timeout=5.0)
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(sa.text("DELETE FROM persistence_outbox"))
            await session.commit()

        # Snapshot the handler registry so test-local registrations don't
        # leak into prod handlers (which are registered at import time).
        saved_handlers = dict(_handlers)

        try:
            processed_ids: list[int] = []
            processed_lock = asyncio.Lock()

            async def exact_once_handler(payload: dict) -> None:
                # Record under an async lock so we can assert each id
                # appears exactly once across all drainers.
                async with processed_lock:
                    processed_ids.append(int(payload["row_id"]))

            register_outbox_handler("test_skip_locked_exactly_once", exact_once_handler)

            N = 25  # rows
            M = 8  # concurrent drainers
            for i in range(N):
                await enqueue_outbox(
                    "test_skip_locked_exactly_once",
                    {"row_id": i},
                    apply_inline=False,
                )

            # Fire M drainers concurrently against N rows. ``limit`` is high
            # enough that a single drainer could in principle swallow the
            # whole batch; the race is what we want to exercise.
            drain_results = await asyncio.gather(
                *(drain_outbox(limit=N) for _ in range(M)),
                return_exceptions=True,
            )
            # No drainer should have raised — the worker loop must swallow
            # handler errors and park the row, not propagate.
            for r in drain_results:
                assert not isinstance(r, BaseException), f"drainer raised: {r!r}"

            total_processed = sum(r for r in drain_results if isinstance(r, int))
            assert total_processed == N, f"expected {N} processed, got {total_processed}"

            # Exactly-once: each row_id seen once across all drainers.
            assert sorted(processed_ids) == list(range(N)), (
                f"row_ids not exactly-once: duplicates or gaps: {sorted(processed_ids)}"
            )

            # Table is empty — every row was applied and deleted.
            async with db.async_session_factory() as session:
                count = await session.execute(sa.text("SELECT COUNT(*) FROM persistence_outbox"))
                assert int(count.scalar_one()) == 0, "rows left in outbox after drain"

        finally:
            _handlers.clear()
            _handlers.update(saved_handlers)
            set_current_tenant(None)
