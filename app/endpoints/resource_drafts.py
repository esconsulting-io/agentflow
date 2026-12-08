"""Create catalog resources from the exact persisted definition a user reviewed."""

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictStr, ValidationError

from app.api_errors import ApiError, api_error_responses
from app.endpoints import agents, guardrails
from app.knowledge_base_authoring import create_knowledge_base_definition
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.artifacts.json_contract import canonical_json_hash
from framework.error_codes import ErrorCode
from framework.identity.authorization import principal_can_administer_agent_resources
from framework.knowledge.authoring import KnowledgeBaseCreateDefinition
from framework.security.redaction import redact_text
from framework.services.catalog_draft_service import CatalogDraftError, require_catalog_draft
from framework.services.resource_drafts import ResourceDraftAlreadyCreated, ResourceDraftCreation, ResourceDraftKind

router = APIRouter(tags=["resource-drafts"])
CurrentUser = Annotated[AuthenticatedPrincipal, Depends(get_current_user)]


class ResourceFromDraftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    draft_id: str = Field(min_length=1, max_length=255)
    expected_content_hash: StrictStr = Field(pattern=r"^[a-f0-9]{64}$")


class ResourceDraftReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    resource_type: ResourceDraftKind
    resource_id: str
    job_id: str | None = None


async def _create_from_draft(
    kind: ResourceDraftKind, body: ResourceFromDraftRequest, request: Request, principal: AuthenticatedPrincipal
) -> ResourceDraftReceipt:
    if not principal_can_administer_agent_resources(principal):
        raise ApiError(403, ErrorCode.PERMISSION_DENIED, "Tenant admin permission required for resource creation.")
    try:
        draft = await require_catalog_draft(body.draft_id, kind, principal.user_id)
        if canonical_json_hash(draft.content) != body.expected_content_hash:
            raise CatalogDraftError("The draft changed during review. Reload it and review again.")
        creation = ResourceDraftCreation(body.draft_id, kind, draft.content, principal)
        if draft.state.get("discarded"):
            raise CatalogDraftError("A discarded draft cannot be created.")
        if draft.state.get("created"):
            return ResourceDraftReceipt(
                resource_type=kind, resource_id=draft.state[f"{kind}_id"], job_id=draft.state.get("job_id")
            )
        definition = draft.content["definition"]
        if kind == "agent":
            result = await agents._create_agent(
                agents.AgentCreateRequest.model_validate(definition), request, principal, draft_creation=creation
            )
        elif kind == "guardrail":
            result = await guardrails._create_guardrail(
                guardrails.GuardrailCreateRequest.model_validate(definition), principal, draft_creation=creation
            )
        else:
            result = await create_knowledge_base_definition(
                KnowledgeBaseCreateDefinition.model_validate(definition), request, principal, draft_creation=creation
            )
            return ResourceDraftReceipt(resource_type=kind, resource_id=result.knowledge_base_id, job_id=result.job_id)
        return ResourceDraftReceipt(resource_type=kind, resource_id=result.id)
    except ResourceDraftAlreadyCreated as exc:
        return ResourceDraftReceipt(resource_type=kind, resource_id=exc.resource_id, job_id=exc.job_id)
    except CatalogDraftError as exc:
        raise ApiError(409, ErrorCode.CATALOG_DRAFT_CONFLICT, str(exc)) from exc
    except ValidationError as exc:
        errors: list[JsonValue] = [
            {"path": ".".join(str(part) for part in error["loc"]), "message": redact_text(error["msg"])}
            for error in exc.errors(include_input=False)
        ]
        raise ApiError(
            422,
            ErrorCode.CATALOG_DRAFT_INVALID,
            "The draft definition is invalid.",
            {"errors": errors},
        ) from exc


@router.post(
    "/agents/from-draft",
    response_model=ResourceDraftReceipt,
    status_code=201,
    responses=api_error_responses(403, 404, 409, 422, 503),
)
async def create_agent_from_draft(
    body: ResourceFromDraftRequest, request: Request, principal: CurrentUser
) -> ResourceDraftReceipt:
    return await _create_from_draft("agent", body, request, principal)


@router.post(
    "/guardrails/from-draft",
    response_model=ResourceDraftReceipt,
    status_code=201,
    responses=api_error_responses(403, 404, 409, 422, 503),
)
async def create_guardrail_from_draft(
    body: ResourceFromDraftRequest, request: Request, principal: CurrentUser
) -> ResourceDraftReceipt:
    return await _create_from_draft("guardrail", body, request, principal)


@router.post(
    "/knowledge-bases/from-draft",
    response_model=ResourceDraftReceipt,
    status_code=201,
    responses=api_error_responses(403, 404, 409, 422, 503),
    openapi_extra={"x-agentflow-heavy-route": True},
)
async def create_knowledge_base_from_draft(
    body: ResourceFromDraftRequest, request: Request, principal: CurrentUser
) -> ResourceDraftReceipt:
    return await _create_from_draft("knowledge_base", body, request, principal)
