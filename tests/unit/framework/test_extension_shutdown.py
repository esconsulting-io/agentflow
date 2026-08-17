from __future__ import annotations

import asyncio

import pytest

from framework.extensions import register_extension_shutdown_hook
from framework.extensions.contributions import ExtensionContributionError, extension_contribution_registry
from framework.extensions.shutdown import run_extension_shutdown_hooks

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.fixture(autouse=True)
def restore_contributions():
    snapshot = extension_contribution_registry.snapshot()
    try:
        yield
    finally:
        extension_contribution_registry.restore(snapshot)


@pytest.mark.asyncio
async def test_extension_shutdown_hooks_run_once_within_one_deadline() -> None:
    calls: list[str] = []

    async def close_first() -> None:
        calls.append("first")

    async def close_second() -> None:
        calls.append("second")

    register_extension_shutdown_hook("customer.first", close_first)
    register_extension_shutdown_hook("customer.second", close_second)
    register_extension_shutdown_hook("customer.first", close_first)

    assert await run_extension_shutdown_hooks(timeout_seconds=1) == ()
    assert sorted(calls) == ["first", "second"]


@pytest.mark.asyncio
async def test_extension_shutdown_reports_failures_and_timeout_without_skipping_other_hooks() -> None:
    completed = asyncio.Event()

    async def fail() -> None:
        raise RuntimeError("cleanup failed")

    async def finish() -> None:
        completed.set()

    async def hang() -> None:
        await asyncio.Event().wait()

    register_extension_shutdown_hook("customer.fail", fail)
    register_extension_shutdown_hook("customer.finish", finish)
    register_extension_shutdown_hook("customer.hang", hang)

    failures = await run_extension_shutdown_hooks(timeout_seconds=0.01)

    assert completed.is_set()
    assert [(failure.hook_id, failure.reason) for failure in failures] == [
        ("customer.fail", "cleanup failed"),
        ("customer.hang", "timed out"),
    ]


def test_extension_shutdown_hooks_reject_invalid_or_duplicate_owners() -> None:
    async def close() -> None:
        return None

    async def replacement() -> None:
        return None

    with pytest.raises(ExtensionContributionError, match="hook_id"):
        register_extension_shutdown_hook("Customer Hook", close)

    register_extension_shutdown_hook("customer.close", close)
    with pytest.raises(ExtensionContributionError, match="already registered"):
        register_extension_shutdown_hook("customer.close", replacement)

    with pytest.raises(ExtensionContributionError, match="async callable"):
        register_extension_shutdown_hook("customer.sync", lambda: None)  # type: ignore[arg-type]
