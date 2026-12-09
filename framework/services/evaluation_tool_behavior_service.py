"""Tenant-scoped availability and batched validation for saved evaluation responses."""

from collections.abc import Mapping, Sequence

from jsonschema.exceptions import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from framework.database.connection import tenant_session_scope
from framework.database.migration_models import ToolModel
from framework.evals.tool_behavior import EvaluationToolMock, validate_tool_mock
from framework.security.redaction import redact_text
from framework.tools.registry import tool_registry
from framework.tools.tool import Tool


async def available_mock_tools(*, session: AsyncSession | None = None) -> list[Tool]:
    tools = await tool_registry.list_tenant_tools()
    async with tenant_session_scope(session) as session:
        active_ids = {
            str(value)
            for value in await session.scalars(
                select(ToolModel.id).where(ToolModel.available.is_(True), ToolModel.archived_at.is_(None))
            )
        }
    return [tool for tool in tools if str(tool.id) in active_ids]


async def validate_saved_tool_mocks(values: Sequence[EvaluationToolMock | Mapping[str, object]] | None) -> None:
    if values is None or len(values) == 0:
        return
    mocks = [EvaluationToolMock.model_validate(mock) for mock in values]
    tools = {str(tool.id): tool for tool in await available_mock_tools()}
    for mock in mocks:
        tool = tools.get(mock.tool_id)
        if tool is None:
            raise ValueError(f"Mocked tool is unavailable: {mock.tool_name}")
        try:
            validate_tool_mock(mock, tool)
        except (ValueError, ValidationError) as exc:
            # Schema validators include the instance in str(exc); expose only the reason.
            detail = f"{exc.json_path}: {exc.message}" if isinstance(exc, ValidationError) else str(exc)
            raise ValueError(redact_text(f"{mock.tool_name}: {detail}", max_chars=500)) from exc
