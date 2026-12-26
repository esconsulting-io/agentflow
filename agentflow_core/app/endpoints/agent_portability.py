"""Portable authored settings with exhaustive, explicit destination resource bindings."""

from typing import Annotated, Literal, cast

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from agentflow_core.agent_tool_requirements import REQUIREMENT_CONFIG_KEY, USER_DISABLED_CONFIG_KEY
from agentflow_core.app.api_errors import ApiError, api_error_responses
from agentflow_core.app.authorization import AGENT_AUTHOR, authorize
from agentflow_core.app.endpoints import agents
from agentflow_core.app.endpoints.catalog_scope import bind_catalog_scope
from agentflow_core.app.endpoints.knowledge_bases.authorization import knowledge_base_assignment_authorizer
from agentflow_core.catalog.agent_catalog_access import AgentCatalogAccessDenied, require_agent_catalog_read_access
from agentflow_core.catalog.assignment import ASSIGNMENT_OVERRIDE_KEYS
from agentflow_core.database.agent_definition_history import agent_definition_document
from agentflow_core.database.agent_portability import load_agent, read_portable_resources, read_resource_references
from agentflow_core.database.connection import get_database
from agentflow_core.error_codes import ErrorCode
from agentflow_core.mentions.assignments import AGENT_MENTION_TYPE_KEYS_METADATA_KEY
from agentflow_core.mentions.catalog import list_mention_types
from agentflow_core.models.response_policy import reply_mode
from agentflow_core.plugins.contracts import PluginProviderUnavailableError
from agentflow_core.security.redaction import is_sensitive_key, redact_text

router = APIRouter(prefix="/agents", tags=["Agents"])


class PortableAgentConfiguration(agents.AgentCreateRequest):
    """Every resource list is explicit; installation defaults are never part of an import."""

    # Portable documents deliberately require the selections which ordinary create may omit for the template.
    tool_ids: list[str] = Field(...)  # pyright: ignore[reportGeneralTypeIssues]
    skill_ids: list[str] = Field(...)  # pyright: ignore[reportGeneralTypeIssues]
    artifact_type_ids: list[str] = Field(...)  # pyright: ignore[reportGeneralTypeIssues]
    knowledge_base_ids: list[str] = Field(...)  # pyright: ignore[reportGeneralTypeIssues]
    prompt_block_ids: list[str] = Field(...)  # pyright: ignore[reportGeneralTypeIssues]
    mention_type_ids: list[str] = Field(...)  # pyright: ignore[reportGeneralTypeIssues]
    parent_ids: list[str] = Field(...)  # pyright: ignore[reportGeneralTypeIssues]
    required_tool_ids: list[str] = Field(description="Tools derived by the destination's resource requirements.")
    prior_disabled_tool_ids: list[str] = Field(
        description="Required tools the source user had disabled before convergence."
    )
    block_mutations: list[agents.PromptBlockCreateMutation] | None = Field(default=None, exclude=True)
    tool_approval_overrides: dict[str, bool] | None = Field(default=None, exclude=True)
    icon_type: str | None = Field(default=None, exclude=True)

    @model_validator(mode="after")
    def validate_portable_scope(self) -> "PortableAgentConfiguration":
        if self.guardrail_ids or self.block_mutations is not None or self.icon_type is not None:
            raise ValueError("Import resources separately, then bind existing destination resources")
        if self.tool_approval_overrides is not None:
            raise ValueError("Portable documents use tool_assignment_overrides")
        if set(self.required_tool_ids) & set(self.tool_ids):
            raise ValueError("Selected and required tool references must be disjoint")
        agents.validate_resource_uuid_ids(self.required_tool_ids, "required_tool_ids")
        agents.validate_resource_uuid_ids(self.prior_disabled_tool_ids, "prior_disabled_tool_ids")
        if not set(self.prior_disabled_tool_ids) <= set(self.required_tool_ids):
            raise ValueError("Prior disabled choices must reference required tools")
        if set(self.tool_assignment_overrides) != set(self.tool_ids) | set(self.required_tool_ids):
            raise ValueError("Portable tool overrides must contain exactly every assigned tool id")
        return self


class AgentResourceReference(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal[
        "tool_ids",
        "required_tool_ids",
        "skill_ids",
        "artifact_type_ids",
        "knowledge_base_ids",
        "prompt_block_ids",
        "mention_type_ids",
        "parent_ids",
        "sub_agent_ids",
        "prompt_chip_agent_names",
    ]
    id: str = Field(min_length=1)
    name: str = Field(min_length=1)


class PortableAgentDocument(BaseModel):
    model_config = ConfigDict(extra="forbid")
    format: Literal["agentflow.agent.v1"]
    configuration: PortableAgentConfiguration
    references: list[AgentResourceReference] = Field(
        description="Source names for review, never destination lookup rules."
    )

    @model_validator(mode="after")
    def validate_references(self) -> "PortableAgentDocument":
        expected = {
            (kind, key)
            for kind in AgentResourceBindings.model_fields
            if kind != "prompt_chip_agent_names"
            for key in getattr(self.configuration, kind)
        }
        expected.update(
            ("prompt_chip_agent_names", chip.target_agent_name)
            for chip in self.configuration.prompt_chips or []
            if chip.target_agent_name is not None
        )
        actual = {(ref.kind, ref.id) for ref in self.references}
        if actual != expected or len(actual) != len(self.references):
            raise ValueError("Reference metadata must identify exactly every source resource")
        return self


class AgentResourceBindings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tool_ids: dict[str, str]
    required_tool_ids: dict[str, str]
    skill_ids: dict[str, str]
    artifact_type_ids: dict[str, str]
    knowledge_base_ids: dict[str, str]
    prompt_block_ids: dict[str, str]
    mention_type_ids: dict[str, str]
    parent_ids: dict[str, str]
    sub_agent_ids: dict[str, str]
    prompt_chip_agent_names: dict[str, str]


class ImportAgentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document: PortableAgentDocument
    name: Annotated[str, Field(min_length=1, max_length=255)]
    bindings: AgentResourceBindings

    @model_validator(mode="after")
    def validate_bindings(self) -> "ImportAgentRequest":
        for kind in AgentResourceBindings.model_fields:
            bindings = getattr(self.bindings, kind)
            source = (
                {
                    chip.target_agent_name
                    for chip in self.document.configuration.prompt_chips or []
                    if chip.target_agent_name is not None
                }
                if kind == "prompt_chip_agent_names"
                else getattr(self.document.configuration, kind)
            )
            if set(bindings) != set(source):
                raise ValueError(f"{kind} bindings must contain exactly every source resource id")
            if len(set(bindings.values())) != len(bindings):
                raise ValueError(f"{kind} bindings cannot collapse distinct source resources")
        if set(self.bindings.required_tool_ids.values()) & set(self.bindings.tool_ids.values()):
            raise ValueError("Selected and required tool bindings cannot collapse distinct source resources")
        agents.validate_resource_uuid_ids(list(self.bindings.required_tool_ids.values()), "required_tool_ids")
        return self


def _contains_secret(value: object) -> bool:
    if isinstance(value, dict):
        return any(is_sensitive_key(key) or _contains_secret(item) for key, item in value.items())
    if isinstance(value, list):
        return any(_contains_secret(item) for item in value)
    return isinstance(value, str) and redact_text(value, max_chars=max(len(value), 1)) != value


@router.get(
    "/{agent_id}/export", response_model=PortableAgentDocument, responses=api_error_responses(403, 404, 409, 503)
)
async def export_agent(
    agent_id: agents.AgentIdPath, http_request: Request, current_user: agents.CurrentUser
) -> PortableAgentDocument:
    try:
        current_user = await bind_catalog_scope(http_request, current_user)
        authorize_kbs = await knowledge_base_assignment_authorizer(http_request, current_user)
    except PluginProviderUnavailableError:
        raise ApiError(
            503, ErrorCode.CATALOG_SCOPE_UNAVAILABLE, "Resource scope validation is temporarily unavailable."
        ) from None
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        await agents.load_configurable_agent_config(agent_id, current_user, session=session)
        row = await load_agent(session, agent_id)
        assert row is not None
        if cast(bool, row.is_system_agent):
            raise ApiError(
                409, ErrorCode.AGENT_EXPORT_UNSUPPORTED, "Code-defined agents must be installed from their package."
            )
        resources = await read_portable_resources(session, agent_id)
        if resources.pop("guardrails"):
            raise ApiError(
                409, ErrorCode.AGENT_EXPORT_UNSUPPORTED, "Configured guardrail instances cannot be ported faithfully."
            )
        if resources["prompt_block_ids"] is None:
            raise ApiError(
                409, ErrorCode.AGENT_EXPORT_UNSUPPORTED, "Save an explicit prompt composition before exporting."
            )
        metadata = row.extra_metadata if row.extra_metadata is not None else {}
        if not isinstance(metadata, dict):
            raise ApiError(409, ErrorCode.AGENT_EXPORT_UNSUPPORTED, "The saved agent metadata is not an object.")
        if set(metadata) - {
            "label",
            "icon_color",
            "animation_type",
            "reply_mode",
            "locked_arguments",
            AGENT_MENTION_TYPE_KEYS_METADATA_KEY,
            "ui_created",
            "created_via",
            "agent_lab_origin",
            "evaluation_origin",
            "initial_configuration",
            "tenant_configurable_llm",
            "system_agent_overridden_fields",
        }:
            raise ApiError(409, ErrorCode.AGENT_EXPORT_UNSUPPORTED, "The agent has non-portable metadata.")
        mention_types = await list_mention_types(db, include_unavailable=True, session=session)
        selected_keys = metadata.get(AGENT_MENTION_TYPE_KEYS_METADATA_KEY)
        if selected_keys is not None and set(selected_keys) - {item.key for item in mention_types}:
            raise ApiError(
                409, ErrorCode.AGENT_EXPORT_UNSUPPORTED, "A selected mention type is no longer in the catalog."
            )
        resources["mention_type_ids"] = [
            item.id
            for item in mention_types
            if (item.available if selected_keys is None else item.key in selected_keys)
        ]
        configs = resources.pop("tool_configs")
        resources["tool_ids"] = [key for key in resources["tool_ids"] if key not in resources["required_tool_ids"]]
        managed = {
            REQUIREMENT_CONFIG_KEY,
            "_managed_by_kb_capability",
            USER_DISABLED_CONFIG_KEY,
            "_required_by",
            "disabled_reason",
        }
        if any(
            not isinstance(config, dict) or set(config) - ASSIGNMENT_OVERRIDE_KEYS - managed
            for config in configs.values()
        ):
            raise ApiError(409, ErrorCode.AGENT_EXPORT_UNSUPPORTED, "An assigned tool has non-portable configuration.")
        if any(
            USER_DISABLED_CONFIG_KEY in config and type(config[USER_DISABLED_CONFIG_KEY]) is not bool
            for config in configs.values()
        ):
            raise ApiError(409, ErrorCode.AGENT_EXPORT_UNSUPPORTED, "A saved prior tool choice is malformed.")
        resources["prior_disabled_tool_ids"] = sorted(
            key for key, config in configs.items() if config.get(USER_DISABLED_CONFIG_KEY) is True
        )
        settings = {
            **agent_definition_document(row)["definition"],
            **resources,
            "available": cast(bool, row.available),
            "keep_messages": cast(int, row.keep_messages),
            "reply_mode": reply_mode(metadata),
            "tool_assignment_overrides": {
                key: {k: v for k, v in config.items() if k in ASSIGNMENT_OVERRIDE_KEYS}
                for key, config in configs.items()
            },
        }
        if _contains_secret(settings):
            raise ApiError(
                409,
                ErrorCode.AGENT_EXPORT_UNSUPPORTED,
                "Authored settings contain sensitive values; remove them before export.",
            )
        try:
            portable_configuration = PortableAgentConfiguration.model_validate(settings)
            try:
                await require_agent_catalog_read_access(
                    session,
                    current_user,
                    skill_ids=portable_configuration.skill_ids,
                    artifact_type_ids=portable_configuration.artifact_type_ids,
                    prompt_block_ids=portable_configuration.prompt_block_ids,
                    agent_id=agent_id,
                )
            except AgentCatalogAccessDenied as exc:
                raise ApiError(403, ErrorCode.AGENT_CATALOG_DENIED, str(exc)) from exc
            kb_authorization = await authorize_kbs(portable_configuration.knowledge_base_ids, session)
            if kb_authorization.readable_ids != set(portable_configuration.knowledge_base_ids):
                raise ApiError(
                    403, ErrorCode.AGENT_EXPORT_SCOPE_DENIED, "An agent knowledge base is outside the selected scope."
                )
            references = await read_resource_references(session, agent_id)
            references.extend(
                {"kind": "mention_type_ids", "id": item.id, "name": item.key}
                for item in mention_types
                if item.id in resources["mention_type_ids"]
            )
            references.extend(
                {"kind": "prompt_chip_agent_names", "id": name, "name": name}
                for name in sorted(
                    {
                        chip.target_agent_name
                        for chip in portable_configuration.prompt_chips or []
                        if chip.target_agent_name is not None
                    }
                )
            )
            if _contains_secret(references):
                raise ApiError(
                    409, ErrorCode.AGENT_EXPORT_UNSUPPORTED, "Resource reference metadata contains sensitive values."
                )
            return PortableAgentDocument(
                format="agentflow.agent.v1",
                configuration=portable_configuration,
                references=references,
            )
        except ValidationError as exc:
            raise ApiError(
                409,
                ErrorCode.AGENT_EXPORT_UNSUPPORTED,
                "The saved settings do not satisfy the portable agent contract.",
            ) from exc
        except PluginProviderUnavailableError:
            raise ApiError(
                503, ErrorCode.CATALOG_SCOPE_UNAVAILABLE, "Resource scope validation is temporarily unavailable."
            ) from None


@router.post(
    "/import",
    status_code=201,
    response_model=agents.AgentDetail,
    responses=api_error_responses(403, 409, 422, 503),
    dependencies=[authorize(AGENT_AUTHOR, detail=agents._AUTHOR_MESSAGE)],
)
async def import_agent(
    request: ImportAgentRequest, http_request: Request, current_user: agents.CurrentUser
) -> agents.AgentDetail:
    configuration = request.document.configuration.model_dump()
    if _contains_secret(request.document.model_dump()):
        raise ApiError(422, ErrorCode.AGENT_IMPORT_INVALID, "Portable agent settings cannot contain sensitive values.")
    configuration["name"] = request.name
    for kind in AgentResourceBindings.model_fields:
        if kind == "prompt_chip_agent_names":
            continue
        configuration[kind] = [getattr(request.bindings, kind)[key] for key in configuration[kind]]
    if configuration["prompt_chips"] is not None:
        for chip in configuration["prompt_chips"]:
            if chip["target_agent_name"] is not None:
                chip["target_agent_name"] = request.bindings.prompt_chip_agent_names[chip["target_agent_name"]]
    configuration["sub_agent_assignment_overrides"] = {
        request.bindings.sub_agent_ids[key]: value
        for key, value in configuration["sub_agent_assignment_overrides"].items()
    }
    configuration["tool_assignment_overrides"] = {
        {**request.bindings.tool_ids, **request.bindings.required_tool_ids}[key]: value
        for key, value in configuration["tool_assignment_overrides"].items()
    }
    expected_tool_ids = [*configuration["tool_ids"], *configuration.pop("required_tool_ids")]
    prior_disabled_tool_ids = [
        request.bindings.required_tool_ids[key] for key in configuration.pop("prior_disabled_tool_ids")
    ]
    try:
        create = agents.AgentCreateRequest.model_validate(configuration)
    except (ValidationError, KeyError) as exc:
        raise ApiError(
            422, ErrorCode.AGENT_IMPORT_INVALID, "Destination bindings do not satisfy the agent creation contract."
        ) from exc
    return await agents._create_agent(
        create,
        http_request,
        current_user,
        expected_tool_ids=expected_tool_ids,
        prior_disabled_tool_ids=prior_disabled_tool_ids,
    )
