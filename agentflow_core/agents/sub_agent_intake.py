"""Input intake closure for a background sub-agent finishing its final turn."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
import contextlib
from typing import Any

from sqlalchemy import text

from agentflow_core.models.executable import ExecutionContext
from agentflow_core.utils.startup_slot import StartupSlot

_intake_closure_observer: StartupSlot[Callable[[ExecutionContext], Awaitable[None]]] = StartupSlot(
    missing="No sub-agent intake closure observer is installed."
)


async def close_sub_agent_intake_in_session(session: Any, job_id: str) -> None:
    """Mark the sub-agent job's input intake closed; later messages start another ordinary turn."""
    await session.execute(
        text(
            "UPDATE batch_jobs SET metadata = jsonb_set(metadata, '{config,input_closed}', "
            "'true'::jsonb) WHERE id = :job_id"
        ),
        {"job_id": job_id},
    )


async def sub_agent_intake_closed(context: ExecutionContext) -> None:
    """Report a committed intake closure to the installed observer, if any."""
    if (observer := _intake_closure_observer.value) is not None:
        await observer(context)


@contextlib.contextmanager
def observe_sub_agent_intake_closure_for_testing(
    observer: Callable[[ExecutionContext], Awaitable[None]],
) -> Iterator[None]:
    """Await ``observer`` each time a background sub-agent commits its input intake closure, before its teardown."""
    with _intake_closure_observer.override(observer):
        yield
