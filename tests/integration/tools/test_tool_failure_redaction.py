"""A tool that takes ``runtime`` and fails keeps its own error through ``Tool.run``.

``Tool.run`` attaches ``redact_value(validated_args)`` to the execution error. Those arguments include the
``ToolRuntimeContext`` dataclass, whose browser location and approval policies are ``MappingProxyType`` values and
whose cancellation token is an ``asyncio.Event``. Redaction must walk such a dataclass without deep-copying it, or the
failure report itself raises (``cannot pickle 'mappingproxy' object``) and replaces the tool's real error.
"""

import json
import uuid

import pytest

from framework.decorators import tool
from framework.execution.runtime_context import RuntimeContext
from framework.models.executable import EventType
from framework.tools.runtime_context import ToolRuntimeContext, build_tool_runtime_context

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


class TenantBucketMissing(RuntimeError):
    pass


@tool(name="tool_failure_redaction_probe", description="Failure redaction probe", auth="internal")
async def _save_report(name: str, *, runtime: ToolRuntimeContext) -> dict[str, str]:
    """Probe that always fails like a storage write to a missing bucket.

    Args:
        name: File name.
    """
    raise TenantBucketMissing(f"storage bucket for {name} does not exist")


async def test_runtime_tool_failure_reports_its_own_error() -> None:
    probe = _save_report.get()
    runtime = build_tool_runtime_context(
        call_id=f"call_{uuid.uuid4().hex[:16]}",
        request_context=RuntimeContext(
            memory_enabled=True,
            browser_location={"city": "Austin", "coords": {"lat": 30.27, "lon": -97.74}},
            tool_approval_policies={"always": ["send_email"]},
        ),
    )

    errors = []
    async for event in probe.run(input=json.dumps({"name": "q3.pdf"}), runtime=runtime, stream=True, verbose=False):
        if event.type == EventType.ERROR:
            errors.append(event.content)

    assert len(errors) == 1, errors
    message = json.dumps(errors[0])
    assert "storage bucket for q3.pdf does not exist" in message
    assert "pickle" not in message
