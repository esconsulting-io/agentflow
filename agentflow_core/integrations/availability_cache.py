"""Deduplicate integration lookups within one request."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TypeVar, cast

from agentflow_core.context.tool_context import ensure_request_cache
from agentflow_core.evals.context import active_eval_attempt
from agentflow_core.utils.shared_read import SharedRead

_AvailabilityT = TypeVar("_AvailabilityT")


_REQUEST_CACHE_AVAILABILITY_TASKS_KEY = "integration_availability_tasks"


async def resolve_request_cached_integration_availability(
    key: tuple[str, ...],
    resolver: Callable[[], Awaitable[_AvailabilityT]],
) -> _AvailabilityT:
    """Share an owned availability lookup within the current request, including cancellation-safe in-flight work.

    Extension keys must start with their owner namespace and include the exact
    tenant and canonical requester when availability depends on that requester.
    """
    binding = active_eval_attempt()
    if binding is not None:
        key = (
            binding.request.eval_environment,
            binding.resources.lease_id,
            str(binding.resources.generation),
            *key,
        )
    request_cache = ensure_request_cache()
    tasks = cast(
        dict[tuple[str, ...], SharedRead[object]],
        request_cache.setdefault(_REQUEST_CACHE_AVAILABILITY_TASKS_KEY, {}),
    )
    resolution = tasks.get(key)
    if resolution is None or resolution.closing:

        async def resolve() -> object:  # The request cache holds lookups of every availability type.
            return await resolver()

        resolution = SharedRead(asyncio.ensure_future(resolve()))
        tasks[key] = resolution
    try:
        async with resolution.join() as availability:
            return cast(_AvailabilityT, availability)
    except BaseException:
        if resolution.task.done() and tasks.get(key) is resolution:
            tasks.pop(key, None)
        raise
