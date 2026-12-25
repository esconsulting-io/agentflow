"""
Agent manifest endpoint — what content is registered for this agent?

Returns the prompt blocks, artifact types, skills, tools, and sub-agents
assigned to a given agent. Single-query introspection. Tools and sub-agents
are returned as ``[{name, id, description}]`` entries so external consumers
(UI, tests) always get the canonical ID alongside the human-readable name.

Every tool and sub-agent also carries its approval contract for this agent and
whether automated (unattended workflow) runs may use it, so automation authoring
can tell which approvals an owner may pre-authorize:

- ``approval.mode``: ``always`` (asks before every call), ``conditional`` (asks
  only when ``asks_when`` holds; nothing can waive it) or ``none``;
- ``approval.pre_authorizable``: whether the automation's owner may pre-authorize
  an ``always`` approval to run unattended (False for tools that declare it
  mandatory);
- ``approval.fingerprint``: the tool's approval-contract fingerprint a grant
  records (``tool_pre_authorization.approval_fingerprint``), so a changed
  approval config clears the grant;
- ``automated_runs``: False when the executable is never offered to automated runs.
"""

from __future__ import annotations

from typing import Any, Literal, TypedDict

from fastapi import APIRouter, Path, Security
from pydantic import BaseModel, Field

from agentflow_core.agents.agent import Agent
from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints.catalog_scope import get_catalog_inspection_principal
from agentflow_core.app.endpoints.principal_guards import MACHINE_AGENT_CHAT_SCOPE
from agentflow_core.app.endpoints.shared import get_agent_by_id
from agentflow_core.approval_config import ApprovalConfig
from agentflow_core.approvals.tool_pre_authorization import approval_contract
from agentflow_core.artifacts import list_artifacts
from agentflow_core.artifacts.action_metadata import resolve_artifact_action_surface
from agentflow_core.artifacts.defaults import ArtifactAutoOpen, get_artifact_runtime_config
from agentflow_core.catalog_exposure import is_artifact_exposed_in_catalog, is_tool_exposed_in_catalog
from agentflow_core.database.connection import get_database
from agentflow_core.error_codes import ErrorCode
from agentflow_core.execution_contract import ExecutionType
from agentflow_core.prompts.block_registry import Category, prompt_block_registry
from agentflow_core.skills import list_skills
from agentflow_core.tool_auth import ToolAuth
from agentflow_core.tools.integration_dependencies import integration_dependencies_to_dicts

router = APIRouter(tags=["manifests"])

ApprovalMode = Literal["none", "always", "conditional"]


class ManifestStaticPromptBlock(BaseModel):
    name: str
    category: Category
    order: int | None
    description: str | None
    roles: list[str]


class ManifestDynamicPromptBlock(BaseModel):
    name: str
    category: Category
    ttl: int | None
    description: str | None
    roles: list[str]


class ManifestPrompts(BaseModel):
    static: list[ManifestStaticPromptBlock] = Field(description="Static prompt blocks in render order.")
    dynamic: list[ManifestDynamicPromptBlock]


class ManifestArtifactType(BaseModel):
    id: str
    name: str
    label: str
    icon: str
    actions: list[str]
    action_metadata: dict[str, dict[str, Any]]
    supports_streaming: bool
    display_mode: str
    auto_open: ArtifactAutoOpen
    stream_progress: bool
    stream_result: bool


class ManifestSkill(BaseModel):
    id: str
    name: str
    description: str


class ManifestApproval(BaseModel):
    mode: ApprovalMode = Field(
        description="`always` asks before every call, `conditional` asks only when `asks_when` holds, `none` never."
    )
    pre_authorizable: bool = Field(description="Whether an automation's owner may pre-authorize an `always` approval.")
    asks_when: str | None
    fingerprint: str | None = Field(description="The approval-contract fingerprint a pre-authorization grant records.")


class ManifestDeclaredIntegrationDependency(BaseModel):
    """An integration dependency the tool declares."""

    provider_id: str | None
    required: bool
    visibility: str
    capability: str | None = None


class ManifestRegisteredIntegrationDependency(BaseModel):
    """An integration dependency registered for the tool name."""

    integration_id: str
    mode: str


class ManifestTool(BaseModel):
    id: str
    name: str
    description: str | None
    auth: ToolAuth | None
    supports_async: bool
    client_dependencies: list[str]
    integration_dependencies: (
        list[ManifestDeclaredIntegrationDependency] | list[ManifestRegisteredIntegrationDependency]
    ) = Field(description="The tool's declared dependencies when it declares any, else those registered for its name.")
    approval: ManifestApproval
    automated_runs: bool = Field(description="False when the tool is never offered to automated runs.")


class ManifestSubAgent(BaseModel):
    id: str | None = Field(description="The sub-agent's agent id.")
    name: str
    description: str | None
    approval: ManifestApproval
    automated_runs: bool


class AgentManifest(BaseModel):
    """The content catalog assigned to one agent."""

    agent: str = Field(description="The agent name.")
    prompts: ManifestPrompts
    artifacts: list[ManifestArtifactType]
    skills: list[ManifestSkill]
    tools: list[ManifestTool]
    sub_agents: list[ManifestSubAgent]


# Read-only; a delegated workflow token (the automation owner's, agent-chat scope) may read it so the API can
# validate automations against the agent's real catalog. The machine principal is bound to its token's tenant,
# and the catalog inspection principal binds the verified catalog scope (ownership) for every caller.
_MANIFEST_READER = Security(get_catalog_inspection_principal, scopes=[MACHINE_AGENT_CHAT_SCOPE])


@router.get(
    "/agents/{agent_id}/manifest",
    summary="Get an agent's content manifest",
    response_model=AgentManifest,
    dependencies=[_MANIFEST_READER],
)
async def get_agent_manifest(agent_id: str = Path(..., description="The agent id")) -> AgentManifest:
    """Return the content catalog assigned to the agent via the junction tables."""
    agent = await get_agent_by_id(agent_id)
    name = agent.name
    db_agent_id = _require_db_agent_id(agent, name)
    db = await get_database()
    return AgentManifest.model_validate(
        {
            "agent": name,
            "prompts": prompts(name, role=agent.role),
            "artifacts": await artifacts(db, db_agent_id),
            "skills": await skills(db, db_agent_id),
            "tools": tools(agent),
            "sub_agents": sub_agents(agent),
        }
    )


def _require_db_agent_id(agent: Agent, name: str) -> str:
    agent_id = getattr(agent, "_db_agent_id", None)
    if not agent_id:
        raise ApiError(404, ErrorCode.AGENT_NOT_FOUND, f"Agent '{name}' not found")
    return agent_id


def prompts(agent_name: str, *, role=None) -> dict[str, list[dict]]:
    """Split prompt blocks into static + dynamic buckets, preserving render order."""
    static_regs = prompt_block_registry.list(agent_name, role=role, block_type="static")
    static_regs.sort(key=lambda r: r.order if r.order is not None else 10_000)
    static = [
        {
            "name": r.name,
            "category": r.category,
            "order": r.order,
            "description": r.description,
            "roles": list(r.roles),
        }
        for r in static_regs
    ]

    dynamic_regs = prompt_block_registry.list(agent_name, role=role, block_type="dynamic")
    dynamic = [
        {
            "name": r.name,
            "category": r.category,
            "ttl": r.ttl,
            "description": r.description,
            "roles": list(r.roles),
        }
        for r in dynamic_regs
    ]
    return {"static": static, "dynamic": dynamic}


async def artifacts(db, agent_id: str) -> list[dict]:
    result = []
    for spec in await list_artifacts(db=db, agent_id=agent_id):
        if not is_artifact_exposed_in_catalog(spec.name):
            continue
        runtime_config = get_artifact_runtime_config(spec)
        action_surface = resolve_artifact_action_surface(spec.name, spec.actions, backend_mode="replace")
        result.append(
            {
                "id": spec.id,
                "name": spec.name,
                "label": spec.label,
                "icon": spec.icon,
                "actions": list(action_surface.action_names),
                "action_metadata": action_surface.action_metadata,
                "supports_streaming": spec.supports_streaming,
                "display_mode": spec.display_mode,
                "auto_open": runtime_config["auto_open"],
                "stream_progress": runtime_config["stream_progress"],
                "stream_result": runtime_config["stream_result"],
            }
        )
    return result


async def skills(db, agent_id: str) -> list[dict]:
    return [
        {"id": skill.id, "name": skill.name, "description": skill.description}
        for skill in await list_skills(db=db, agent_id=agent_id)
    ]


def _integration_dependencies_payload(tool) -> list[dict]:
    declared = getattr(tool, "integration_dependencies", ()) or ()
    if declared:
        return integration_dependencies_to_dicts(declared)
    return [
        {"integration_id": dependency.integration_id, "mode": dependency.mode.value}
        for dependency in tool.toolkit_integration_dependencies
    ]


class ManifestApprovalPayload(TypedDict):
    """ManifestApproval as the dict the manifest builders assemble."""

    mode: ApprovalMode
    pre_authorizable: bool
    asks_when: str | None
    fingerprint: str | None


def manifest_approval(agent: Agent, executable: Any) -> ManifestApprovalPayload:
    """How ``executable`` asks for approval when ``agent`` runs it, and whether an automation owner can
    pre-authorize it (the same contract and fingerprint as ``POST /approvals/tool-contracts``)."""
    effective: ApprovalConfig | None = agent.tool_manager.get_effective_approval_config(executable.name)
    asks_when: str | None = getattr(executable, "approval_condition", None)
    mode: ApprovalMode
    if effective is not None and effective.enabled:
        mode = "always"
    elif asks_when is not None:
        mode = "conditional"
    else:
        mode = "none"
    contract = approval_contract(executable.name, getattr(executable, "approval_config", None))
    return {
        "mode": mode,
        "pre_authorizable": mode == "always" and contract["pre_authorizable"],
        "asks_when": asks_when,
        "fingerprint": contract["approval_fingerprint"],
    }


def tools(agent: Agent) -> list[dict]:
    """Return registered tool metadata for the agent.

    Filters out sub-agent entries: since #353, sub-agents and tools share
    the same ``ToolManager`` registry and are discriminated by
    ``role``. Sub-agents surface through :func:`sub_agents` with the
    DB-canonical ID; including them here too would duplicate the entry
    under a per-process ``Tool`` UUID that isn't valid at any API boundary.

    Names stay as the LLM-facing dispatch key; IDs are the source-of-truth
    for data crossing API boundaries.
    """
    return [
        {
            "id": tool.id,
            "name": tool.name,
            "description": getattr(tool, "description", None),
            "auth": tool.auth,
            "supports_async": tool.supports_async,
            "client_dependencies": list(getattr(tool, "client_dependencies", ()) or []),
            "integration_dependencies": _integration_dependencies_payload(tool),
            "approval": manifest_approval(agent, tool),
            "automated_runs": tool.automated_runs,
        }
        for tool in agent.get_tools()
        if tool.role == ExecutionType.TOOL and is_tool_exposed_in_catalog(tool.name)
    ]


def sub_agents(agent: Agent) -> list[dict]:
    """Return ``[{name, id, description}]`` for sub-agents registered on the agent.

    ``id`` is the sub-agent's tenant DB UUID (``_db_agent_id``) — the same
    key the ``POST /agents/{agent_id}/sub-agents/{sub_agent_id}/run`` endpoint
    expects. Falls back to the in-process runtime UUID (``SubAgent.id``)
    only when a sub-agent was registered without a DB backing (unusual in
    production; test and script flows).
    """
    return [
        {
            "id": getattr(sub_agent, "_db_agent_id", None) or getattr(sub_agent, "id", None),
            "name": sub_agent.name,
            "description": getattr(sub_agent, "description", None),
            "approval": manifest_approval(agent, sub_agent),
            "automated_runs": True,
        }
        for sub_agent in agent.tool_manager.iter_sub_agents()
    ]
