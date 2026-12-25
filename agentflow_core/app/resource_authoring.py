"""Catalog tool adapters. All validation and writes stay in the existing API owners."""

from collections.abc import Sequence
from typing import cast
from uuid import UUID

from fastapi import HTTPException, Request, Response
from pydantic import BaseModel, JsonValue, ValidationError

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints import agents, artifact_types, guardrails, prompt_blocks, skills, tools
from agentflow_core.app.endpoints.knowledge_bases import delete as kb_delete, list_get as kb_read, update as kb_update
from agentflow_core.app.endpoints.knowledge_bases.refresh import refresh_knowledge_base, reindex_knowledge_base
from agentflow_core.app.knowledge_base_authoring import (
    KnowledgeBaseCreateDefinition,
    KnowledgeBaseUpdateDefinition,
    create_knowledge_base_definition,
)
from agentflow_core.catalog.resource_authoring import (
    ResourceOperation,
    ResourceType,
    register_resource_authoring_handler,
)
from agentflow_core.database.connection import get_database
from agentflow_core.exceptions import ToolError
from agentflow_core.identity.authorization import principal_can_administer_agent_resources
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.security.redaction import redact_text
from agentflow_core.utils.db_session import session_scope

_MODELS: dict[ResourceType, tuple[type[BaseModel], type[BaseModel]]] = {
    "skill": (skills.SkillCreateRequest, skills.SkillUpdateRequest),
    "tool": (tools.ToolCreateRequest, tools.ToolUpdateRequest),
    "agent": (agents.AgentCreateRequest, agents.AgentUpdateRequest),
    "guardrail": (guardrails.GuardrailCreateRequest, guardrails.GuardrailUpdateRequest),
    "artifact_type": (artifact_types.ArtifactTypeCreateRequest, artifact_types.ArtifactTypeUpdateRequest),
    "prompt_block": (prompt_blocks.PromptBlockCreateRequest, prompt_blocks.PromptBlockUpdateRequest),
    "knowledge_base": (KnowledgeBaseCreateDefinition, KnowledgeBaseUpdateDefinition),
}


def _json(value: BaseModel | Sequence[BaseModel]) -> JsonValue:
    if not isinstance(value, BaseModel):
        return [item.model_dump(mode="json") for item in value]
    return value.model_dump(mode="json")


async def _read(kind: ResourceType, resource_id: str | None, principal: AuthenticatedPrincipal) -> JsonValue:
    if resource_id is None:
        match kind:
            case "skill":
                result = await skills.list_catalog_skills(principal, include_unavailable=True)
            case "tool":
                result = await tools.list_catalog_tools(
                    principal, include_unavailable=principal_can_administer_agent_resources(principal)
                )
            case "agent":
                result = await agents.list_agents(
                    principal, include_unavailable=principal_can_administer_agent_resources(principal)
                )
            case "guardrail":
                result = await guardrails.list_guardrails(principal, include_unavailable=True)
            case "artifact_type":
                result = await artifact_types.list_artifact_types(principal, include_unavailable=True)
            case "prompt_block":
                result = await prompt_blocks.list_prompt_blocks(principal)
            case "knowledge_base":
                result = await kb_read.list_knowledge_bases(
                    _request(),
                    Response(),
                    principal,
                    include_unavailable=True,
                    management_view=True,
                    name=None,
                    search=None,
                    limit=100,
                )
        return _json(result)
    match kind:
        case "skill":
            # One repeatable-read snapshot includes every support file and the matching revision.

            db = await get_database()
            async with session_scope(db, None) as session:
                await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
                document, revision = await skills._read_skill_document(db, UUID(resource_id), True, session)
            return {"definition": document.model_dump(mode="json"), "revision": revision}
        case "tool":
            return _json(await tools.get_tool_detail(UUID(resource_id), principal))
        case "agent":
            return _json(await agents.get_agent(resource_id, principal))
        case "guardrail":
            return _json(await guardrails.get_guardrail(resource_id, principal))
        case "artifact_type":
            return _json(await artifact_types.get_artifact_type(UUID(resource_id), principal))
        case "prompt_block":
            return _json(await prompt_blocks.get_prompt_block(resource_id, principal))
        case "knowledge_base":
            return _json(await kb_read.get_knowledge_base(_request(), UUID(resource_id), principal))


async def _mutate(
    operation: ResourceOperation,
    kind: ResourceType,
    resource_id: str | None,
    definition: dict[str, JsonValue],
    principal: AuthenticatedPrincipal,
) -> BaseModel | Response:
    # These functions are the HTTP endpoints' actual implementation, not HTTP calls: their in-handler ownership,
    # revision checks, audit writes and invalidation run unchanged, but route dependencies do not, so
    # framework.catalog.resource_authoring limits non-admins to the kinds whose handlers check the caller.
    if operation == "create":
        model = _MODELS[kind][0].model_validate(definition)
        match kind:
            case "skill":
                return await skills.create_skill(
                    cast(skills.SkillCreateRequest, model), current_user=principal, http_request=_request()
                )
            case "tool":
                return await tools.create_tool(cast(tools.ToolCreateRequest, model), principal)
            case "agent":
                return await agents.create_agent(cast(agents.AgentCreateRequest, model), _request(), principal)
            case "guardrail":
                return await guardrails.post_guardrail(cast(guardrails.GuardrailCreateRequest, model), principal)
            case "artifact_type":
                return await artifact_types.create_artifact_type(
                    cast(artifact_types.ArtifactTypeCreateRequest, model), principal
                )
            case "prompt_block":
                return await prompt_blocks.create_prompt_block(
                    cast(prompt_blocks.PromptBlockCreateRequest, model), principal
                )
            case "knowledge_base":
                return await create_knowledge_base_definition(
                    cast(KnowledgeBaseCreateDefinition, model), _request(), principal
                )
    if resource_id is None:
        raise ValueError("An exact resource_id is required for update and delete.")
    if operation == "update":
        return await _update_resource(kind=kind, definition=definition, resource_id=resource_id, principal=principal)
    if definition and kind != "prompt_block":
        raise ValueError("expected_revision is only supported for prompt-block deletion.")
    match kind:
        case "skill":
            return await skills.delete_skill(UUID(resource_id), principal)
        case "tool":
            return await tools.delete_tool(UUID(resource_id), principal)
        case "agent":
            return await agents.delete_agent(resource_id, principal)
        case "guardrail":
            return await guardrails.remove_guardrail(resource_id, principal)
        case "artifact_type":
            return await artifact_types.delete_artifact_type(UUID(resource_id), principal)
        case "prompt_block":
            revision = definition.get("expected_revision")
            if type(revision) is not int or revision < 1:
                raise ValueError("Read the prompt block and supply expected_revision before deleting it.")
            return await prompt_blocks.delete_prompt_block(resource_id, revision, principal)
        case "knowledge_base":
            return await kb_delete.delete_knowledge_base(_request(), UUID(resource_id), principal)


async def _update_resource(
    *, kind: ResourceType, definition: dict[str, JsonValue], resource_id: str, principal: AuthenticatedPrincipal
) -> BaseModel | Response:
    if "expected_revision" in _MODELS[kind][1].model_fields and "expected_revision" not in definition:
        raise ValueError("Read the resource and supply expected_revision before updating it.")
    model = _MODELS[kind][1].model_validate(definition)
    match kind:
        case "skill":
            return await skills.update_skill(cast(skills.SkillUpdateRequest, model), UUID(resource_id), principal)
        case "tool":
            return await tools.update_tool(cast(tools.ToolUpdateRequest, model), UUID(resource_id), principal)
        case "agent":
            return await agents.update_agent(resource_id, cast(agents.AgentUpdateRequest, model), principal)
        case "guardrail":
            return await guardrails.update_guardrail(
                cast(guardrails.GuardrailUpdateRequest, model), resource_id, principal
            )
        case "artifact_type":
            return await artifact_types.update_artifact_type(
                cast(artifact_types.ArtifactTypeUpdateRequest, model), UUID(resource_id), principal
            )
        case "prompt_block":
            return await prompt_blocks.update_prompt_block(
                resource_id, cast(prompt_blocks.PromptBlockUpdateRequest, model), principal
            )
        case "knowledge_base":
            document = cast(KnowledgeBaseUpdateDefinition, model)
            if document.index_operation == "refresh":
                return await refresh_knowledge_base(_request(), UUID(resource_id), principal)
            if document.index_operation == "reindex":
                return await reindex_knowledge_base(_request(), UUID(resource_id), principal)
            return await kb_update.update_knowledge_base(
                _request(),
                UUID(resource_id),
                kb_update.UpdateKnowledgeBaseRequest.model_validate(
                    document.model_dump(exclude={"index_operation"}, exclude_unset=True)
                ),
                principal,
            )


def _request() -> Request:
    """No model-authored headers: catalog operations retain the bound verified principal and scope."""
    return Request({"type": "http", "method": "POST", "path": "/", "headers": []})


async def execute_resource_operation(
    operation: ResourceOperation,
    resource_type: ResourceType,
    resource_id: str | None,
    definition: dict[str, JsonValue],
    principal: AuthenticatedPrincipal,
) -> dict[str, JsonValue]:
    try:
        if operation == "read":
            create, update = _MODELS[resource_type]
            response: dict[str, JsonValue] = {
                "resource_type": resource_type,
                "create_schema": create.model_json_schema(),
                "update_schema": update.model_json_schema(),
                "resource": await _read(resource_type, resource_id, principal),
            }
            if resource_type == "guardrail" and resource_id is None:
                response["available_models"] = list(await guardrails.get_guardrail_models(principal))
            return response
        result = await _mutate(operation, resource_type, resource_id, definition, principal)
        payload = None if isinstance(result, Response) else result.model_dump(mode="json")
        return {
            "operation": operation,
            "resource_type": resource_type,
            "resource_id": resource_id
            if resource_id is not None or payload is None
            else payload["knowledge_base_id" if resource_type == "knowledge_base" and operation == "create" else "id"],
            "result": payload,
        }
    except ValidationError as exc:
        errors = [
            {"path": ".".join(str(part) for part in error["loc"]), "message": redact_text(error["msg"])}
            for error in exc.errors(include_input=False)
        ]
        raise ToolError(
            "Resource definition does not match its schema.", error_type="VALIDATION_ERROR", details={"errors": errors}
        ) from exc
    except ApiError as exc:
        raise ToolError(redact_text(exc.message), error_type=exc.code) from exc
    except HTTPException as exc:
        raise ToolError(redact_text(str(exc.detail)), error_type=f"HTTP_{exc.status_code}") from exc
    except ValueError as exc:
        raise ToolError(redact_text(str(exc)), error_type="VALIDATION_ERROR") from exc


def register_resource_authoring_runtime() -> None:
    register_resource_authoring_handler(execute_resource_operation)
