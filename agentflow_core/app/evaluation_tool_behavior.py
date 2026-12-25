"""Tenant-scoped availability and batched validation for saved evaluation responses."""

from collections.abc import Mapping, Sequence

from jsonschema.exceptions import ValidationError
from sqlalchemy import String, cast, literal, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.bootstrap.tenant_tools import tenant_tools
from agentflow_core.database.connection import tenant_session_scope
from agentflow_core.database.migration_models import ToolModel
from agentflow_core.evals.tool_behavior import EvaluationToolMock, validate_tool_mock
from agentflow_core.security.redaction import redact_text
from agentflow_core.tools.tool import Tool


async def available_mock_tools(*, session: AsyncSession | None = None) -> list[Tool]:
    await tenant_tools.get_tenant_state()  # The first load opens its own sessions, so it runs before this one opens.
    async with tenant_session_scope(session) as read_session:
        tools = await tenant_tools.list_tenant_tools(session=read_session)
        active_ids = {
            str(value)
            for value in await read_session.scalars(
                select(ToolModel.id).where(ToolModel.available.is_(True), ToolModel.archived_at.is_(None))
            )
        }
    return [tool for tool in tools if str(tool.id) in active_ids]


async def available_mock_tool_page(
    *, after: tuple[str, str] | None, limit: int, session: AsyncSession | None = None
) -> tuple[list[Tool], bool]:
    """Registered, available tools ordered by (name, id) after ``after``: at most ``limit``, and whether more follow.

    The tools table is paged in SQL (byte order, matching the cursor); a row whose tool is not registered in this
    tenant is skipped and the next chunk read, so a page reads ``limit + 1`` rows per chunk, not the whole catalog.
    """
    name = ToolModel.name.collate("C")
    tool_id = cast(ToolModel.id, String).collate("C")
    page: list[Tool] = []
    position = after
    await tenant_tools.get_tenant_state()  # The first load opens its own sessions, so it runs before this one opens.
    async with tenant_session_scope(session) as read_session:
        registered = {str(tool.id): tool for tool in await tenant_tools.list_tenant_tools(session=read_session)}
        while True:
            stmt = select(ToolModel.id, ToolModel.name).where(
                ToolModel.available.is_(True), ToolModel.archived_at.is_(None)
            )
            if position is not None:
                stmt = stmt.where(tuple_(name, tool_id) > tuple_(literal(position[0]), literal(position[1])))
            rows = (await read_session.execute(stmt.order_by(name, tool_id).limit(limit + 1))).all()
            page.extend(registered[str(row.id)] for row in rows if str(row.id) in registered)
            if len(page) > limit or len(rows) <= limit:
                return page[:limit], len(page) > limit
            position = (rows[-1].name, str(rows[-1].id))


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
