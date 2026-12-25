"""Code-defined tools that carry each kind of lockable argument, registered only for the tests that request them."""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Literal

import pytest

from agentflow_core import tool
from agentflow_core.llm.model_registry import JsonSchemaModelArgument, ReasoningEffortValue


async def _argument_lock_probe(
    model: JsonSchemaModelArgument | None = None,
    reasoning_effort: ReasoningEffortValue | None = None,
    aspect_ratio: Literal["16:9", "1:1", "9:16"] = "16:9",
) -> str:
    """Probe carrying a chat-model, a reasoning-effort and a defaulted choice argument.

    Args:
        model: Chat model.
        reasoning_effort: Reasoning effort.
        aspect_ratio: Stage aspect ratio.
    """
    return "ok"


async def _argument_lock_second_probe(
    model: JsonSchemaModelArgument | None = None,
    aspect_ratio: Literal["16:9", "1:1", "9:16"] = "16:9",
) -> str:
    """Probe carrying a chat-model and a defaulted choice argument.

    Args:
        model: Chat model.
        aspect_ratio: Stage aspect ratio.
    """
    return "ok"


@pytest.fixture
def argument_lock_probes(isolate_tool_registry) -> Iterator[SimpleNamespace]:
    """Register both probe tools for one test; the global registry returns to its previous contents afterwards."""
    isolate_tool_registry()
    probe = tool(name="argument_lock_probe", description="Argument lock probe", auth="internal")(_argument_lock_probe)
    second = tool(name="argument_lock_second_probe", description="Second argument lock probe", auth="internal")(
        _argument_lock_second_probe
    )
    yield SimpleNamespace(probe=probe.get(), second=second.get())
