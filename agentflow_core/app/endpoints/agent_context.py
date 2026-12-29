"""``GET /agents/{agent_id}/context``: an agent as its model experiences a new conversation turn.

The prompt and tools come from the builders a chat turn uses (``render_agent_request``); the assigned resources come
from the agent assignment routes' own list callables, and the catalog of resources the agent does not have comes from
the loaders behind the catalog list routes, so every item follows the visibility rules of the route that lists it.
All of those reads share one session (``_read_workspace``).
"""

from dataclasses import dataclass, replace
import re
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Request
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field, JsonValue

from agentflow_core.app.api_errors import api_error_responses
from agentflow_core.app.endpoints.agent_assignment_routes import AgentIdPath, read_assigned
from agentflow_core.app.endpoints.agents import (
    SUB_AGENT_ASSIGNMENTS,
    AgentSummary,
    ResolvedLLMConfig,
    tenant_model_policy,
)
from agentflow_core.app.endpoints.artifact_types import (
    ARTIFACT_TYPE_ASSIGNMENTS,
    ARTIFACT_TYPE_LIST_LIMIT,
    ArtifactTypeSummary,
    _load_summaries as load_artifact_type_summaries,
)
from agentflow_core.app.endpoints.knowledge_bases.list_get import read_knowledge_base_page
from agentflow_core.app.endpoints.knowledge_bases.response_models import KnowledgeBaseSummary
from agentflow_core.app.endpoints.knowledge_bases_catalog import KNOWLEDGE_BASE_ASSIGNMENTS
from agentflow_core.app.endpoints.manifests import ApprovalMode, manifest_approval
from agentflow_core.app.endpoints.prompts import PromptReader, _load_agent_prompt_blocks, render_agent_request
from agentflow_core.app.endpoints.shared import AgentPromptBlocksResponse, SystemPromptPreviewRequest, get_agent_by_id
from agentflow_core.app.endpoints.skills import (
    SKILL_ASSIGNMENTS,
    SKILL_LIST_LIMIT,
    SkillSummary,
    _load_summaries as load_skill_summaries,
)
from agentflow_core.app.endpoints.tools import (
    TOOL_ASSIGNMENTS,
    TOOL_LIST_LIMIT,
    AgentToolSummary,
    ToolAssignment,
    ToolSummary,
    _load_summaries as load_tool_summaries,
)
from agentflow_core.app.middleware.auth import security
from agentflow_core.catalog.agent_catalog_service import agent_metadata_read_session
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.context.system_context import PromptPart
from agentflow_core.context.tool_context import get_runtime_resources
from agentflow_core.database.connection import get_database
from agentflow_core.database.session import DbRow
from agentflow_core.execution.scoped_runtime import merge_runtime_effective_settings
from agentflow_core.execution_contract import ExecutionType
from agentflow_core.identity.authorization import principal_can_author_agent_resources
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.llm.model_registry import get_model_spec, sort_model_ids_for_display
from agentflow_core.llm.reasoning import supported_reasoning_efforts_payload
from agentflow_core.llm.tenant_model_access import resolve_scope_provider_access
from agentflow_core.llm.tenant_model_policy import TenantModelPolicy
from agentflow_core.llm.tenant_resolution import get_available_chat_model_ids
from agentflow_core.models.agent_models import AgentConfig
from agentflow_core.prompts.block_registry import prompt_block_registry
from agentflow_core.prompts.catalog import PromptBlockCatalogItem
from agentflow_core.settings.run_preferences import load_user_settings
from agentflow_core.tenant_models.model_settings import resolve_model_access_availability
from agentflow_core.tenant_models.tenant_llm_service import get_tenant_llm_service, resolved_agent_llm_config
from agentflow_core.utils.json_types import JsonObject

router = APIRouter(tags=["agents"])

API = "/api/v1"
# The conversation id dynamic blocks render with: the context is a new conversation that has no id yet.
NEW_CONVERSATION_ID = "{conversation_id}"
# Runtime parts of the system message that depend only on the agent's configuration and invocation position.
_AGENT_CONFIGURED_PARTS = frozenset(
    {"child_delegation", "direct_invocation", "delegated_invocation", "response_preferences", "system_prompt_override"}
)
# The longest one-line description an available item carries; its route returns the full text.
_ONE_LINE_CHARS = 120
_SENTENCE_END = re.compile(r"(?<=[.!?])\s")
# The largest page the knowledge base list route serves.
_KNOWLEDGE_BASE_PAGE = 500

Placement = Literal["system", "user_prefix", "turn_context", "reminder"]
Varies = Literal["fixed", "workspace", "request"]


class AgentContextModel(BaseModel):
    """The model and generation settings the agent's turns run with."""

    llm: ResolvedLLMConfig = Field(description="Model, sampling values, output limit and reasoning a turn sends.")
    stored_llm_config: dict[str, JsonValue] = Field(description="The agent's stored settings; absent keys resolve.")
    voice: str
    style: str
    verbosity: str
    max_turns: int = Field(description="Most tool-calling turns one run may take.")


class AgentContextPromptBlock(BaseModel):
    """One named part of the prompt, in the order the model reads it."""

    name: str = Field(description="The prompt block id, or the runtime section name for a part with no block.")
    title: str | None = Field(description="The block's catalog label; null for a runtime section.")
    description: str | None
    origin: Literal["assigned", "default", "runtime"] = Field(
        description=(
            "`assigned`: in the agent's saved prompt composition. `default`: a catalog block the agent receives "
            "without assigning it. `runtime`: a section the runtime writes (invocation, user profile, response "
            "preferences)."
        )
    )
    source: Literal["workspace", "agent", "framework", "base", "bundled", "extension", "runtime"] = Field(
        description=(
            "Who authored the text: a workspace or agent-owned block, code (framework, base content, a bundled "
            "pack or an extension), or the runtime."
        )
    )
    kind: Literal["static", "dynamic", "runtime"] = Field(
        description="`static` text, `dynamic` text a builder renders per request, or a `runtime` section."
    )
    placement: Placement = Field(
        description=(
            "`system` is in the system message. Before the user's content, `user_prefix` comes first, then "
            "`turn_context` and `reminder` inside <turn_context> and <system_reminders>."
        )
    )
    varies: Varies = Field(
        description=(
            "`fixed`: the same for every conversation. `workspace`: changes with workspace content, the same for "
            "every user. `request`: can differ per user or conversation; shown as rendered for a new conversation "
            "by the requesting user."
        )
    )
    text: str = Field(description="The exact text the model receives.")
    route: str | None = Field(description="The route that returns the block in full; null for a runtime section.")


class AgentContextPrompt(BaseModel):
    """The prompt of a new conversation's first turn.

    The system message is the ``system`` blocks' texts joined by blank lines. Dynamic blocks render as they do for a
    new conversation by the requesting user; a conversation id renders as ``{conversation_id}``.
    """

    blocks: list[AgentContextPromptBlock]


class AgentContextApproval(BaseModel):
    mode: ApprovalMode = Field(
        description="`always` asks before every call, `conditional` asks only when `asks_when` holds, `none` never."
    )
    asks_when: str | None


class AgentContextTool(BaseModel):
    """A function the model can call, exactly as sent: ``{"type": "function", "function": {name, description,
    parameters: input_schema}}``."""

    name: str
    description: str
    input_schema: dict[str, JsonValue]
    kind: Literal["tool", "sub_agent"] = Field(description="`sub_agent` delegates to the agent in sub_agents.")
    id: str | None = Field(description="The tool or sub-agent id; null for a function the runtime adds.")
    source: str | None = Field(description="Tool lifecycle owner: system, mcp_server, toolkit or custom.")
    approval: AgentContextApproval | None = Field(description="Null for a function the runtime adds.")
    workspace_approval_required: bool | None = Field(description="The tool's workspace approval default.")
    assignment: ToolAssignment | None = Field(description="Null when the tool is not assigned.")
    locked_arguments: list[str] = Field(
        description="Arguments the workspace fixes to a value, hidden from the model; values are not shown."
    )
    bound_arguments: dict[str, str] = Field(
        description="Arguments the workspace fills from a system value, hidden from the model: argument to value name."
    )
    route: str | None


class AgentContextSkill(BaseModel):
    id: str
    name: str
    description: str
    tags: list[str]
    required_tools: list[str]
    required_skills: list[str]
    required_artifacts: list[str]
    in_run: bool = Field(description="Whether a turn includes it; a skill whose requirements are unavailable is not.")
    route: str


class AgentContextKnowledgeBase(BaseModel):
    id: str
    name: str
    description: str | None
    document_count: int
    chunk_count: int
    in_run: bool = Field(description="Whether a turn may read it.")
    route: str


class AgentContextArtifactType(BaseModel):
    id: str
    name: str
    label: str
    description: str
    in_run: bool = Field(description="Whether a turn may author it.")
    route: str


class AgentContextSubAgent(BaseModel):
    id: str
    name: str
    description: str | None = Field(description="The delegation function's description the model reads.")
    approval: AgentContextApproval
    model: str | None
    reasoning: dict[str, Any] | None
    tool_count: int
    route: str = Field(description="The sub-agent's own context.")


_ONE_LINE_DESCRIPTION = "The first sentence of its description, at most 120 characters."
_ITEM_ROUTE = "The route that returns an item in full, with the item's id in place of {id}."


class AvailableItem(BaseModel):
    """A resource the agent does not have."""

    id: str
    title: str
    description: str = Field(description=_ONE_LINE_DESCRIPTION)


class AvailableItems(BaseModel):
    route: str = Field(description=_ITEM_ROUTE)
    items: list[AvailableItem]


class AvailablePromptBlock(AvailableItem):
    owner_agent_id: str | None = Field(
        description="The agent that owns the block; when set, read it with ?owner_agent_id=<this value>."
    )


class AvailablePromptBlocks(BaseModel):
    route: str = Field(description=_ITEM_ROUTE)
    items: list[AvailablePromptBlock]


class AvailableModel(BaseModel):
    """A model the agent can be set to, with the reasoning settings it accepts."""

    id: str
    title: str
    description: str = Field(description=_ONE_LINE_DESCRIPTION)
    reasoning_efforts: list[str] = Field(
        description="The reasoning efforts it accepts, in order; empty when it has no effort setting. Any other effort "
        "is rejected."
    )
    default_reasoning_effort: str | None = Field(description="The effort it runs at when none is set.")
    reasoning_can_be_disabled: bool = Field(
        description="Whether reasoning can be turned off (effort 'none', reasoning mode 'disabled')."
    )


class AvailableModels(BaseModel):
    route: str = Field(description="The route that lists the models in full.")
    items: list[AvailableModel] = Field(description="Every model the workspace can run, the current one included.")


class AgentContextAvailable(BaseModel):
    """What could be added, without bodies; open an item with its kind's route before proposing it."""

    prompt_blocks: AvailablePromptBlocks
    tools: AvailableItems
    skills: AvailableItems
    knowledge_bases: AvailableItems
    artifact_types: AvailableItems
    models: AvailableModels


class AgentContextRevisions(BaseModel):
    agent: int = Field(description="The agent definition revision.")
    prompt_config: int = Field(description="The prompt composition revision (PUT prompt-blocks expected_revision).")
    prompt_catalog: str = Field(description="The prompt block catalog revision the composition was read against.")


class AgentContextResponse(BaseModel):
    """An agent as its model experiences the first turn of a new conversation by the requesting user."""

    id: str
    name: str
    description: str | None
    role: Literal["agent", "sub_agent"]
    revisions: AgentContextRevisions
    model: AgentContextModel
    prompt: AgentContextPrompt
    tools: list[AgentContextTool]
    skills: list[AgentContextSkill]
    knowledge_bases: list[AgentContextKnowledgeBase]
    artifact_types: list[AgentContextArtifactType]
    sub_agents: list[AgentContextSubAgent]
    available: AgentContextAvailable


async def _accessible_chat_models(policy: TenantModelPolicy, tenant_id: str) -> list[str]:
    model_ids = sort_model_ids_for_display(get_available_chat_model_ids(policy))
    access = await resolve_scope_provider_access(
        get_tenant_llm_service(),
        tenant_id=tenant_id,
        model_ids=model_ids,
        credential_mode=policy.mode,
    )
    return [
        model_id
        for model_id in model_ids
        if resolve_model_access_availability(
            model_id, provider_access=access.get(model_id), require_provider_access=True
        ).available
    ]


@router.get(
    "/agents/{agent_id}/context",
    summary="Get everything an agent's model receives, and what could be added",
    response_model=AgentContextResponse,
    responses=api_error_responses(403, 404, 409, 422),
)
async def get_agent_context(
    agent_id: AgentIdPath,
    request: Request,
    current_user: PromptReader,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(security)],
) -> AgentContextResponse:
    """The agent's model settings, its prompt block by block, its tools as sent, its resources, and a table of
    contents of the prompt blocks, tools, skills, knowledge bases, artifact types and models it does not have."""
    reads = await _read_workspace(agent_id, request, current_user)
    composition, config = reads.composition, reads.config
    tool_rows, skill_rows, kb_rows, artifact_rows = reads.tools, reads.skills, reads.knowledge_bases, reads.artifacts
    sub_agent_rows = reads.sub_agents
    agent = await get_agent_by_id(agent_id)
    rendered = await render_agent_request(
        SystemPromptPreviewRequest(),
        id=agent_id,
        agent=agent,
        current_user=current_user,
        user_settings=merge_runtime_effective_settings(reads.user_settings, current_user),
        credentials=credentials,
        http_request=request,
        conversation_id=NEW_CONVERSATION_ID,
    )
    resources = get_runtime_resources()
    assert resources is not None, "A turn binds its resource composition"
    available_ids = await _accessible_chat_models(reads.policy, current_user.tenant_name)
    policy = replace(reads.policy, runtime_allowed_models=frozenset(available_ids))
    llm = ResolvedLLMConfig.model_validate(resolved_agent_llm_config(policy, config.llm_config))
    catalog = {item.id: item for item in composition.blocks}
    assigned_blocks = set(composition.prompt_block_ids)
    rendered_names = {part.name for part in rendered.system_parts} | {part.name for _, part in rendered.user_parts}
    skill_names = {skill.name for skill in resources.skills}
    artifact_names = {artifact.name for artifact in resources.artifacts}
    run_kb_ids = set(() if rendered.knowledge_base_ids is None else rendered.knowledge_base_ids)
    executables = {executable.name: executable for executable in agent.tool_manager.iter_sub_agents()}
    turn_tools = [_tool(definition, agent, {row.name: row for row in tool_rows}) for definition in rendered.tools]
    # A tool the turn already sends, assigned or added by the runtime, is not something the agent lacks.
    turn_tool_names = {tool.name for definition in rendered.tools if (tool := _executable(agent, definition))}
    return AgentContextResponse(
        id=agent_id,
        name=config.name,
        description=config.description,
        role="sub_agent" if agent.role == ExecutionType.SUB_AGENT else "agent",
        revisions=AgentContextRevisions(
            agent=config.revision, prompt_config=composition.revision, prompt_catalog=composition.catalog_revision
        ),
        model=AgentContextModel(
            llm=llm,
            stored_llm_config=config.llm_config,
            voice=config.voice,
            style=config.style,
            verbosity=config.verbosity,
            max_turns=config.max_turns,
        ),
        prompt=AgentContextPrompt(
            blocks=[
                *(_prompt_block(part, "system", catalog, assigned_blocks) for part in rendered.system_parts),
                *(
                    _prompt_block(part, "user_prefix" if lane == "prefix" else lane, catalog, assigned_blocks)
                    for lane, part in rendered.user_parts
                ),
            ]
        ),
        tools=turn_tools,
        skills=[
            AgentContextSkill(
                id=row.id,
                name=row.name,
                description=row.description,
                tags=row.tags,
                required_tools=row.required_tools,
                required_skills=row.required_skills,
                required_artifacts=row.required_artifacts,
                in_run=row.name in skill_names,
                route=f"{API}/skills/{row.id}",
            )
            for row in skill_rows
        ],
        knowledge_bases=[
            AgentContextKnowledgeBase(
                id=row.id,
                name=row.name,
                description=row.description,
                document_count=row.document_count,
                chunk_count=row.chunk_count,
                in_run=row.id in run_kb_ids,
                route=f"{API}/knowledge-bases/{row.id}",
            )
            for row in kb_rows
        ],
        artifact_types=[
            AgentContextArtifactType(
                id=row.id,
                name=row.name,
                label=row.label,
                description=row.description,
                in_run=row.name in artifact_names,
                route=f"{API}/artifact-types/{row.id}",
            )
            for row in artifact_rows
        ],
        sub_agents=[
            AgentContextSubAgent(
                id=row.id,
                name=row.name,
                description=_function_description(rendered.tools, row.name),
                approval=_approval(agent, executables[row.name]),
                model=row.resolved_llm_config.model,
                reasoning=row.resolved_llm_config.reasoning,
                tool_count=row.tool_count,
                route=f"{API}/agents/{row.id}/context",
            )
            for row in sub_agent_rows
            if row.name in executables
        ],
        available=AgentContextAvailable(
            prompt_blocks=_available_prompt_blocks(composition.blocks, present=rendered_names | assigned_blocks),
            tools=_available(
                [row for row in reads.tool_catalog if row.name not in turn_tool_names],
                assigned={row.id for row in tool_rows},
                title=lambda row: row.display_name,
                route="tools",
            ),
            skills=_available(
                reads.skill_catalog, assigned={row.id for row in skill_rows}, title=lambda row: row.name, route="skills"
            ),
            knowledge_bases=AvailableItems(
                route=f"{API}/knowledge-bases/{{id}}",
                items=[
                    AvailableItem(id=str(row["id"]), title=row["name"], description=_one_line(row["description"]))
                    for row in reads.knowledge_base_catalog
                    if str(row["id"]) not in {kb.id for kb in kb_rows}
                ],
            ),
            artifact_types=_available(
                reads.artifact_catalog,
                assigned={row.id for row in artifact_rows},
                title=lambda row: row.label,
                route="artifact-types",
            ),
            models=AvailableModels(
                route=f"{API}/models",
                items=[_available_model(model_id) for model_id in available_ids],
            ),
        ),
    )


def _available_prompt_blocks(catalog: list[PromptBlockCatalogItem], *, present: set[str]) -> AvailablePromptBlocks:
    return AvailablePromptBlocks(
        route=f"{API}/prompt-blocks/{{id}}",
        items=[
            AvailablePromptBlock(
                id=item.id,
                title=item.label,
                description=_one_line(item.description),
                owner_agent_id=item.owner_agent_id,
            )
            for item in catalog
            if item.available and item.id not in present
        ],
    )


def _prompt_block(
    part: PromptPart, placement: Placement, catalog: dict[str, PromptBlockCatalogItem], assigned: set[str]
) -> AgentContextPromptBlock:
    item = catalog.get(part.name)
    if item is None:
        return AgentContextPromptBlock(
            name=part.name,
            title=None,
            description=None,
            origin="runtime",
            source="runtime",
            kind="runtime",
            placement=placement,
            varies="fixed" if part.name in _AGENT_CONFIGURED_PARTS else "request",
            text=part.text,
            route=None,
        )
    return AgentContextPromptBlock(
        name=part.name,
        title=item.label,
        description=item.description,
        origin="assigned" if part.name in assigned else "default",
        source=_block_source(item),
        kind=item.block_type,
        placement=placement,
        varies=_block_varies(item),
        text=part.text,
        route=_prompt_block_route(item),
    )


def _block_source(
    item: PromptBlockCatalogItem,
) -> Literal["workspace", "agent", "framework", "base", "bundled", "extension"]:
    if item.ownership == "tenant":
        return "workspace"
    if item.ownership == "agent":
        return "agent"
    registration = prompt_block_registry.get_block(item.id)
    origin = registration._content_source if registration is not None else None
    return "framework" if origin is None else origin.layer


def _block_varies(item: PromptBlockCatalogItem) -> Varies:
    if item.block_type == "static":
        return "request" if item.used_inputs else "fixed"
    registration = prompt_block_registry.get_block(item.id)
    shared = registration is not None and registration.cache_scope == "tenant" and registration.scope_key is None
    return "workspace" if shared else "request"


def _prompt_block_route(item: PromptBlockCatalogItem) -> str:
    owner = f"?owner_agent_id={item.owner_agent_id}" if item.owner_agent_id is not None else ""
    return f"{API}/prompt-blocks/{item.id}{owner}"


def _approval(agent: Any, executable: Any) -> AgentContextApproval:
    approval = manifest_approval(agent, executable)
    return AgentContextApproval(mode=approval["mode"], asks_when=approval["asks_when"])


def _function_description(definitions: list[dict[str, Any]], name: str) -> str | None:
    return next(
        (definition["function"]["description"] for definition in definitions if definition["function"]["name"] == name),
        None,
    )


def _executable(agent: Any, definition: dict[str, Any]) -> Any:
    """The registered tool or sub-agent behind a function definition; None for a function the runtime adds."""
    return agent.tool_manager.get_tool(agent.tool_manager.resolve_tool_name(definition["function"]["name"]))


def _tool(definition: dict[str, Any], agent: Any, assigned: dict[str, Any]) -> AgentContextTool:
    function = definition["function"]
    name = function["name"]
    executable = _executable(agent, definition)
    sub_agent_id = (
        executable._db_agent_id if executable is not None and executable.role == ExecutionType.SUB_AGENT else None
    )
    row = None if executable is None else assigned.get(executable.name)
    return AgentContextTool(
        name=name,
        description=function["description"],
        input_schema=function["parameters"],
        kind="tool" if sub_agent_id is None else "sub_agent",
        id=sub_agent_id if sub_agent_id is not None else None if row is None else row.id,
        source=row.kind if row is not None else None,
        approval=None if executable is None else _approval(agent, executable),
        workspace_approval_required=row.approval_required if row is not None else None,
        assignment=row.assignment if row is not None else None,
        locked_arguments=sorted(row.locked_arguments) if row is not None else [],
        bound_arguments=dict(row.bound_arguments) if row is not None else {},
        route=f"{API}/tools/{row.id}" if row is not None else None,
    )


@dataclass(frozen=True, slots=True)
class _WorkspaceReads:
    """What the context reads from the tenant database, all on one session."""

    composition: AgentPromptBlocksResponse
    config: AgentConfig
    user_settings: JsonObject
    policy: TenantModelPolicy
    tools: list[AgentToolSummary]
    skills: list[SkillSummary]
    knowledge_bases: list[KnowledgeBaseSummary]
    artifacts: list[ArtifactTypeSummary]
    sub_agents: list[AgentSummary]
    tool_catalog: list[ToolSummary]
    skill_catalog: list[SkillSummary]
    knowledge_base_catalog: list[DbRow]
    artifact_catalog: list[ArtifactTypeSummary]


async def _read_workspace(agent_id: str, request: Request, current_user: AuthenticatedPrincipal) -> _WorkspaceReads:
    """The agent's configuration, assignments and the catalogs the caller can see, read on one consistent session.

    Every read joins the session, so the context costs one checkout here however large the catalogs are; the only
    per-page work is the knowledge base listing's keyset pages of ``_KNOWLEDGE_BASE_PAGE`` rows.
    """
    db = await get_database()
    async with agent_metadata_read_session(db, agent_id=agent_id) as session:
        composition = await _load_agent_prompt_blocks(agent_id, current_user, session=session)
        config = await AgentDefinitionStore(db).get_agent(agent_id, session=session)
        assert config is not None, "The prompt composition read loaded the agent"

        async def assigned(spec: Any) -> Any:
            return await read_assigned(
                spec, request, agent_id, current_user, include_unavailable=False, session=session
            )

        knowledge_base_catalog: list[DbRow] = []
        cursor: str | None = None
        while True:
            page = await read_knowledge_base_page(
                request, current_user, limit=_KNOWLEDGE_BASE_PAGE, cursor=cursor, session=session
            )
            knowledge_base_catalog += page.rows
            cursor = page.next_cursor
            if cursor is None:
                break
        return _WorkspaceReads(
            composition=composition,
            config=config,
            user_settings=await load_user_settings(current_user.user_id, session=session),
            policy=await tenant_model_policy(current_user, session=session),
            tools=await assigned(TOOL_ASSIGNMENTS),
            skills=await assigned(SKILL_ASSIGNMENTS),
            knowledge_bases=await assigned(KNOWLEDGE_BASE_ASSIGNMENTS),
            artifacts=await assigned(ARTIFACT_TYPE_ASSIGNMENTS),
            sub_agents=await assigned(SUB_AGENT_ASSIGNMENTS),
            # The tool list is read by signed-in users, each seeing the tools visible to them; a runtime session sees no
            # tools to add.
            tool_catalog=(
                await load_tool_summaries(
                    current_user, include_unavailable=False, limit=TOOL_LIST_LIMIT, session=session
                )
                if principal_can_author_agent_resources(current_user)
                else []
            ),
            skill_catalog=await load_skill_summaries(
                db,
                current_user=current_user,
                include_files=False,
                include_unavailable=False,
                limit=SKILL_LIST_LIMIT,
                session=session,
            ),
            knowledge_base_catalog=knowledge_base_catalog,
            artifact_catalog=await load_artifact_type_summaries(
                db,
                current_user=current_user,
                include_unavailable=False,
                limit=ARTIFACT_TYPE_LIST_LIMIT,
                session=session,
            ),
        )


def _one_line(text: str | None) -> str:
    """The first sentence of ``text``, cut at a word boundary to ``_ONE_LINE_CHARS``."""
    words = "" if text is None else " ".join(text.split())
    sentence = _SENTENCE_END.split(words, maxsplit=1)[0]
    if len(sentence) <= _ONE_LINE_CHARS:
        return sentence
    return sentence[: _ONE_LINE_CHARS - 1].rsplit(" ", 1)[0].rstrip(",;:") + "…"


def _available(rows: list[Any], *, assigned: set[str], title: Any, route: str) -> AvailableItems:
    return AvailableItems(
        route=f"{API}/{route}/{{id}}",
        items=[
            AvailableItem(id=row.id, title=title(row), description=_one_line(row.description))
            for row in rows
            if row.id not in assigned
        ],
    )


def _available_model(model_id: str) -> AvailableModel:
    spec = get_model_spec(model_id)
    assert spec is not None, "Tenant chat models are catalog models"
    capabilities = spec.reasoning
    efforts = supported_reasoning_efforts_payload(capabilities)
    return AvailableModel(
        id=model_id,
        title=spec.name,
        description=_one_line(spec.description),
        reasoning_efforts=[] if efforts is None else efforts,
        default_reasoning_effort=None if capabilities is None else capabilities.default_effort,
        reasoning_can_be_disabled=capabilities is not None
        and capabilities.state != "mandatory"
        and capabilities.supports_disabled,
    )
