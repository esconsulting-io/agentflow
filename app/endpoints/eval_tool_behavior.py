"""Tool response authoring for evaluation questions; never executes a tool."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from jsonschema.exceptions import ValidationError
from pydantic import BaseModel, ConfigDict, JsonValue
from sqlalchemy import select

from app.endpoints.principal_guards import require_user_principal
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal
from framework.database.connection import get_async_session
from framework.database.migration_models import Conversation, ConversationPart
from framework.evals.tool_behavior import EvaluationToolMock, tool_contract_hash, tool_output_schema, validate_tool_mock
from framework.security.redaction import redact_value
from framework.services.evaluation_tool_behavior_service import available_mock_tools, validate_saved_tool_mocks

router = APIRouter()


class EvaluationMockToolResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tool_id: str
    tool_name: str
    label: str
    server_name: str | None = None
    assigned_to_agent: bool = False


class EvaluationMockTemplateResponse(EvaluationMockToolResponse):
    contract_hash: str
    output_schema: dict[str, Any] | None
    response: JsonValue
    source: Literal["saved_result", "schema", "none"]
    is_mcp: bool


async def validate_question_tool_mocks(questions: Any) -> None:
    try:
        await validate_saved_tool_mocks([mock for question in questions for mock in question.tool_mocks])
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/mock-tools", response_model=list[EvaluationMockToolResponse])
async def list_mock_tools(
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
    agent_id: Annotated[str | None, Query(min_length=1)] = None,
) -> list[EvaluationMockToolResponse]:
    require_user_principal(current_user, detail="Evaluation tool behavior requires a user principal.")
    from framework.database.migration_models import AgentTools
    from framework.mcp.runtime_tool import McpTool
    from framework.mcp.service import McpService

    tools = await available_mock_tools()
    servers = {
        server.id: server
        for server in await McpService.list_servers_by_ids(
            tool.mcp_config.server_id for tool in tools if isinstance(tool, McpTool)
        )
    }
    assigned = set()
    if agent_id is not None:
        async with get_async_session() as session:
            assigned = {
                str(value)
                for value in await session.scalars(
                    select(AgentTools.tool_id).where(AgentTools.agent_id == agent_id, AgentTools.is_active.is_(True))
                )
            }
    return sorted(
        [
            EvaluationMockToolResponse(
                tool_id=str(tool.id),
                tool_name=tool.name,
                label=tool.mcp_config.remote_tool_name.replace("_", " ").capitalize()
                if isinstance(tool, McpTool)
                else tool.label or tool.name,
                server_name=servers[tool.mcp_config.server_id].display_name
                if isinstance(tool, McpTool) and tool.mcp_config.server_id in servers
                else None,
                assigned_to_agent=str(tool.id) in assigned,
            )
            for tool in tools
        ],
        key=lambda tool: (not tool.assigned_to_agent, tool.label.lower()),
    )


@router.get("/mock-tools/{tool_id}", response_model=EvaluationMockTemplateResponse)
async def get_mock_template(
    tool_id: Annotated[str, Path(min_length=1, max_length=255)],
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
) -> EvaluationMockTemplateResponse:
    require_user_principal(current_user, detail="Evaluation tool behavior requires a user principal.")
    tool = next((tool for tool in await available_mock_tools() if str(tool.id) == tool_id), None)
    if tool is None:
        raise HTTPException(404, "Tool is unavailable")
    schema = tool_output_schema(tool)
    # A result from before the current tool revision cannot seed a different response contract.
    predicates = [
        Conversation.owner_user_id == current_user.user_id,
        ConversationPart.tool_name == tool.name,
        ConversationPart.part_type == "tool_response",
        ConversationPart.status == "completed",
        ConversationPart.output_data.is_not(None),
    ]
    if tool.updated_at is not None:
        predicates.append(ConversationPart.started_at >= tool.updated_at)
    async with get_async_session() as session:
        row = (
            await session.execute(
                select(ConversationPart.output_data)
                .join(Conversation, Conversation.id == ConversationPart.conversation_id)
                .where(*predicates)
                .order_by(ConversationPart.started_at.desc())
                .limit(1)
            )
        ).first()
    response = None if row is None else redact_value(row[0])
    source = "schema" if schema is not None else "none"
    if row is not None:
        candidate = EvaluationToolMock(
            tool_id=tool_id, tool_name=tool.name, contract_hash=tool_contract_hash(tool), response=response
        )
        try:
            validate_tool_mock(candidate, tool)
        except (ValueError, ValidationError):
            # A historical result is merely an optional authoring aid, never a live fallback.
            response = None
        else:
            source = "saved_result"
    return EvaluationMockTemplateResponse(
        tool_id=tool_id,
        tool_name=tool.name,
        label=tool.label or tool.name,
        contract_hash=tool_contract_hash(tool),
        output_schema=schema,
        response=response,
        source=source,
        is_mcp=getattr(tool, "mcp_config", None) is not None,
    )
