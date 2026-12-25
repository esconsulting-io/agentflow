"""Tool catalog and handlers for agent MCP servers.

Each handler reuses the agent's own runtime surfaces so authorization never drifts from the agent itself:
prompt blocks come from the context-block builder, skills and knowledge bases go through the registered
``load_skill`` / ``retrieval`` / ``read_kb_document`` tools with an explicit ``ToolRuntimeContext``. Those tools are
read-only.

``ask_agent`` (opt-in per exposure) runs a full agent turn through the same chat pipeline as SPA chat, as the
signed-in user: ``app.mcp_server.delegation`` mints that user's own upstream API token, so the agent's tools get the
user's permissions and audit identity. Runs are deduplicated and outlive one call (``framework.agent_mcp.run_service``),
and approval prompts are declined because MCP clients cannot answer them mid-turn.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from typing import Any, Final

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
import mcp_types as types

from agentflow_core.agent_mcp.contract import (
    ASK_AGENT_TOOL,
    GET_AGENT_RUN_TOOL,
    MCP_SCOPE,
    READ_SCOPE,
    RUN_SCOPE,
    AgentMcpToolName,
)
from agentflow_core.agent_mcp.run_service import (
    RUN_HEARTBEAT_SECONDS,
    UNCERTAIN_RUN_ERROR,
    AgentMcpRun,
    finish_run,
    get_run,
    renew_run_lease,
    run_request_key,
    start_or_reuse_run,
)
from agentflow_core.app.agent_chat_execution import execute_agent_chat
from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints.prompts import preview_system_prompt_for_agent
from agentflow_core.app.endpoints.shared import BaseAgentRequest, SystemPromptPreviewRequest, get_agent_by_id
from agentflow_core.app.mcp_server.context import AgentMcpRequestContext
from agentflow_core.app.mcp_server.delegation import delegated_user
from agentflow_core.app.mcp_server.oauth.upstream import UpstreamDelegationError
from agentflow_core.database.connection import get_database
from agentflow_core.exceptions import ToolError
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.execution.scoped_runtime import merge_runtime_effective_settings, runtime_resource_is_enabled
from agentflow_core.models.events import USER_INTERACTION_EVENT_TYPES
from agentflow_core.models.executable import EventType
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_text
from agentflow_core.settings.run_preferences import load_user_settings
from agentflow_core.skills import filter_skills_for_runtime, list_skills
from agentflow_core.skills.skill import list_skill_file_entries
from agentflow_core.tool_auth import require_tool_runtime_policy
from agentflow_core.tools.registry import tool_registry
from agentflow_core.tools.runtime_context import ToolRuntimeContext, build_tool_runtime_context, tool_runtime_scope
from agentflow_core.utils.json_types import JsonObject
from agentflow_core.utils.kwargs_utils import build_call_id
from agentflow_core.utils.serialization import safe_json_serialize

logger = get_logger()

_READ_ONLY = types.ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)

# How long one ask_agent / get_agent_run call waits for the turn before returning a "running" handle. Under the usual
# MCP client tool timeouts, so a slow turn hands back a run_id instead of timing out and being retried blindly.
RUN_WAIT_SECONDS: Final = 45.0
_RUN_POLL_SECONDS: Final = 2.0
MAX_MESSAGE_CHARS: Final = 32_000


class AgentMcpToolError(Exception):
    """A tool failure whose message is safe to show to the MCP client."""


def _schema(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": required or [], "additionalProperties": False}


_NON_BLANK = {"type": "string", "minLength": 1, "pattern": r"^\S(.*\S)?$"}

TOOL_DEFINITIONS: dict[AgentMcpToolName, types.Tool] = {
    "get_prompt": types.Tool(
        name="get_prompt",
        title="Get agent prompt",
        description=(
            "Return this agent's system prompt as it is rendered for you, plus the individual prompt blocks it is "
            "built from. Use it to adopt the agent's persona, rules, and company context in your own session."
        ),
        input_schema=_schema({}),
        annotations=_READ_ONLY,
    ),
    "list_skills": types.Tool(
        name="list_skills",
        title="List agent skills",
        description="List the skills enabled for this agent, with descriptions, tags, and support files.",
        input_schema=_schema({"tag": {**_NON_BLANK, "maxLength": 64, "description": "Only skills with this tag."}}),
        annotations=_READ_ONLY,
    ),
    "get_skill": types.Tool(
        name="get_skill",
        title="Get a skill",
        description=(
            "Read a skill's instructions (action='read', default), list its support files (action='list'), or search "
            "its files (action='search' with query). Pass the exact skill name from list_skills."
        ),
        input_schema=_schema(
            {
                "name": {**_NON_BLANK, "maxLength": 128},
                "file_path": {**_NON_BLANK, "maxLength": 512, "description": "File relative to the skill root."},
                "action": {"type": "string", "enum": ["read", "list", "search"], "default": "read"},
                "query": {**_NON_BLANK, "maxLength": 200, "description": "Required for action='search'."},
            },
            ["name"],
        ),
        annotations=_READ_ONLY,
    ),
    "list_knowledgebases": types.Tool(
        name="list_knowledgebases",
        title="List knowledge bases",
        description="List the knowledge bases this agent can search that you are allowed to read.",
        input_schema=_schema({}),
        annotations=_READ_ONLY,
    ),
    "search_knowledgebase": types.Tool(
        name="search_knowledgebase",
        title="Search knowledge bases",
        description=(
            "Search this agent's knowledge bases. Returns passages with kb:// source URIs and citation ids. Pass KB "
            "ids or names from list_knowledgebases to narrow the search, or a kb:// source to search one document. "
            "Use read_knowledgebase_document with a source URI to read the full document."
        ),
        input_schema=_schema(
            {
                "query": {**_NON_BLANK, "maxLength": 2000},
                "knowledge_bases": {
                    "type": "array",
                    "items": {**_NON_BLANK, "maxLength": 255},
                    "uniqueItems": True,
                    "maxItems": 50,
                },
                "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 5},
                "search_type": {"type": "string", "enum": ["semantic", "keyword", "hybrid"], "default": "hybrid"},
                "source": {**_NON_BLANK, "maxLength": 4096},
            },
            ["query"],
        ),
        annotations=_READ_ONLY,
    ),
    "read_knowledgebase_document": types.Tool(
        name="read_knowledgebase_document",
        title="Read a knowledge base document",
        description="Read a knowledge base document by the kb://<kb_id>/<document_id> source URI from search results.",
        input_schema=_schema(
            {
                "source": {**_NON_BLANK, "maxLength": 4096},
                "start_line": {"type": "integer", "minimum": 1, "default": 1},
                "max_lines": {"type": "integer", "minimum": 0, "default": 0, "description": "0 reads to the end."},
            },
            ["source"],
        ),
        annotations=_READ_ONLY,
    ),
    "ask_agent": types.Tool(
        name="ask_agent",
        title="Ask the agent",
        description=(
            "Send a message to this agent and get its answer. The agent works as you, with its own tools, skills and "
            "knowledge, and with your permissions, so it can create and change records. Pass the returned "
            "conversation_id to continue the same conversation. If the agent is still working when this call "
            "returns, the result has status 'running': call get_agent_run with its run_id; do not resend the message. "
            "An identical message on the same conversation reuses any unfinished run, even if completion is "
            "uncertain. Completed runs are reused for 15 minutes after completion. Pass a new request_id to "
            "deliberately send it again. Steps that need approval in AgentFlow are declined."
        ),
        input_schema=_schema(
            {
                "message": {**_NON_BLANK, "maxLength": MAX_MESSAGE_CHARS},
                "conversation_id": {**_NON_BLANK, "maxLength": 255},
                "request_id": {
                    **_NON_BLANK,
                    "maxLength": 128,
                    "description": "Optional. A new value sends an identical message again instead of reusing a run.",
                },
            },
            ["message"],
        ),
        annotations=types.ToolAnnotations(
            read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=True
        ),
    ),
}

GET_AGENT_RUN_DEFINITION = types.Tool(
    name=GET_AGENT_RUN_TOOL,
    title="Get an agent run",
    description=(
        "Wait for and return the result of an ask_agent run that was still running. Call it again while the status "
        "is 'running'."
    ),
    input_schema=_schema({"run_id": {"type": "string", "format": "uuid", "maxLength": 36}}, ["run_id"]),
    annotations=_READ_ONLY,
)


def visible_tool_names(context: AgentMcpRequestContext) -> tuple[str, ...]:
    """Tools enabled on the exposure, plus ``get_agent_run`` whenever ``ask_agent`` is enabled."""
    enabled = tuple(
        name
        for name in context.exposure.enabled_tools
        if (
            RUN_SCOPE in context.granted_scopes
            if name == ASK_AGENT_TOOL
            else bool(context.granted_scopes & {READ_SCOPE, MCP_SCOPE})
        )
    )
    return (*enabled, GET_AGENT_RUN_TOOL) if ASK_AGENT_TOOL in enabled else enabled


def tool_definition(name: str) -> types.Tool:
    return GET_AGENT_RUN_DEFINITION if name == GET_AGENT_RUN_TOOL else TOOL_DEFINITIONS[name]  # type: ignore[index]


def _tool_runtime(context: AgentMcpRequestContext, *, call_id: str) -> ToolRuntimeContext:
    return build_tool_runtime_context(
        call_id=call_id,
        root_call_id=call_id,
        agent_id=context.agent_id,
        tenant_id=context.tenant,
        user_id=context.principal.user_id,
        # Not a conversation turn, so there is no origin type; MCP clients cannot answer approval prompts. These calls
        # only run the agent's skill and knowledge-base readers, which neither read nor write memory.
        request_context=RuntimeContext(interactive_client=False, automated=False, memory_enabled=False),
    )


async def run_agent_tool(context: AgentMcpRequestContext, tool_name: str, arguments: JsonObject) -> Any:
    """Run one of the agent's registered tools exactly as the agent would, and return its result."""
    tool = tool_registry.get_tool(tool_name)
    if tool is None or tool_name not in context.available_tool_names:
        raise AgentMcpToolError(f"This agent does not have the {tool_name} capability enabled.")
    require_tool_runtime_policy(tool_name=tool.name, auth=tool.auth, supports_async=tool.supports_async, blocking=True)
    try:
        validated_arguments = tool.validate_parameters(arguments)
    except ToolError as exc:
        raise AgentMcpToolError(redact_text(str(exc), max_chars=1000)) from exc

    call_id = build_call_id("agent_mcp")
    runtime = _tool_runtime(context, call_id=call_id)
    async with aclosing(tool.run(input=validated_arguments, stream=False, runtime=runtime)) as events:
        async for event in events:
            if event.type in USER_INTERACTION_EVENT_TYPES:
                raise AgentMcpToolError(f"{tool_name} requires approval in AgentFlow and is not available over MCP.")
            if event.call_id != call_id:
                continue
            if event.type == EventType.ERROR:
                content = event.content if isinstance(event.content, dict) else {}
                message = content.get("error_message") or f"{tool_name} failed."
                raise AgentMcpToolError(redact_text(str(message), max_chars=1000))
            if event.type == EventType.END:
                if not isinstance(event.content, dict) or "result" not in event.content:
                    raise AgentMcpToolError(f"{tool_name} ended without a result.")
                return event.content["result"]
    raise AgentMcpToolError(f"{tool_name} ended without a result.")


def _jsonable(value: Any) -> Any:
    return safe_json_serialize(value)


async def _get_prompt(context: AgentMcpRequestContext, _arguments: dict[str, Any]) -> dict[str, Any]:
    """The agent's system prompt as it renders for this caller, with the caller's own authority."""

    principal = context.principal
    preview = await preview_system_prompt_for_agent(
        SystemPromptPreviewRequest(),
        id=context.agent_id,
        agent=await get_agent_by_id(context.agent_id),
        current_user=principal,
        user_settings=merge_runtime_effective_settings(await load_user_settings(principal.user_id), principal),
        credentials=None,
        is_tenant_admin=context.is_tenant_admin,
    )
    return {
        "agent_id": context.agent_id,
        "agent_name": context.agent.name,
        "system_prompt": preview.system_prompt,
        "blocks": [{"block_id": block.block_id, "content": block.body} for block in preview.rendered_blocks],
    }


async def available_skills(context: AgentMcpRequestContext) -> list[Any]:
    if "load_skill" not in context.available_tool_names:
        return []
    db = await get_database()
    skills = await list_skills(db=db, agent_id=context.agent_id)
    skills = [
        skill
        for skill in skills
        if runtime_resource_is_enabled(
            context.principal, resource_type="skill", resource_name=skill.name, resource_id=str(skill.id)
        )
    ]
    return filter_skills_for_runtime(skills, frozenset(context.available_tool_names))


async def _list_skills(context: AgentMcpRequestContext, arguments: dict[str, Any]) -> dict[str, Any]:
    skills = await available_skills(context)
    tag = arguments.get("tag")
    if tag is not None:
        skills = [skill for skill in skills if tag in skill.tags]
    files = await list_skill_file_entries(await get_database(), [skill.id for skill in skills]) if skills else {}
    return {
        "skills": [
            {
                "name": skill.name,
                "description": skill.description,
                "tags": list(skill.tags),
                "files": [entry.path for entry in files.get(skill.id, [])],
            }
            for skill in skills
        ]
    }


async def _get_skill(context: AgentMcpRequestContext, arguments: dict[str, Any]) -> dict[str, Any]:
    action = arguments.get("action", "read")
    tool_arguments: dict[str, Any] = {"skill_name": arguments["name"], "action": action}
    for key in ("file_path", "query"):
        if key in arguments:
            tool_arguments[key] = arguments[key]
    content = await run_agent_tool(context, "load_skill", tool_arguments)
    return {
        "name": arguments["name"],
        "action": action,
        "file_path": arguments.get("file_path"),
        "content": content if isinstance(content, str) else _jsonable(content),
    }


async def _list_knowledgebases(context: AgentMcpRequestContext, _arguments: dict[str, Any]) -> dict[str, Any]:
    if "retrieval" not in context.available_tool_names:
        return {"knowledge_bases": []}
    from agentflow_core.bundled.tools.internal.retrieval import (  # noqa: PLC0415  # LAYER-1[bundled-content]: bundled tools package; app must compose without it (test_application_composition)
        available_knowledge_bases_for_agent,
    )

    runtime = _tool_runtime(context, call_id=build_call_id("agent_mcp"))
    with tool_runtime_scope(runtime):
        knowledge_bases = await available_knowledge_bases_for_agent(context.agent_id)
    return {
        "knowledge_bases": [
            {"id": kb.id, "name": kb.name, "description": kb.description or ""} for kb in knowledge_bases
        ]
    }


async def _search_knowledgebase(context: AgentMcpRequestContext, arguments: dict[str, Any]) -> dict[str, Any]:
    result = await run_agent_tool(context, "retrieval", dict(arguments))
    jsonable = _jsonable(result)
    return jsonable if isinstance(jsonable, dict) else {"result": jsonable}


async def _read_knowledgebase_document(context: AgentMcpRequestContext, arguments: dict[str, Any]) -> dict[str, Any]:
    content = await run_agent_tool(context, "read_kb_document", dict(arguments))
    return {"source": arguments["source"], "content": content if isinstance(content, str) else _jsonable(content)}


# Runs started by this process, so a caller on the same instance awaits the task instead of polling the database.
class _LocalRuns:
    """Run tasks started by this process, by run id; each removes itself when done."""

    __slots__ = ("tasks",)

    def __init__(self) -> None:
        self.tasks: dict[str, asyncio.Task[dict[str, Any]]] = {}


_local_runs = _LocalRuns()


def _run_payload(run: AgentMcpRun) -> dict[str, Any]:
    if run.status == "running" and run.stale:
        return {
            "run_id": run.id,
            "status": "failed",
            "conversation_id": run.conversation_id,
            "error": (
                "Completion of this run cannot be confirmed; it may still be running. Check the conversation "
                "before deliberately sending the message again with a new request_id."
            ),
        }
    if run.status == "running":
        return {
            "run_id": run.id,
            "status": "running",
            "conversation_id": run.conversation_id,
            "message": "The agent is still working. Call get_agent_run with this run_id for the answer.",
        }
    return {"run_id": run.id, "status": run.status, **(run.result or {})}


async def _keep_run_lease(run_id: str, execution: asyncio.Task[dict[str, Any]]) -> None:
    while not execution.done():
        await asyncio.sleep(RUN_HEARTBEAT_SECONDS)
        try:
            renewed = await renew_run_lease(run_id=run_id)
        except Exception:
            logger.error(
                "Agent MCP run heartbeat failed",
                event="agent_mcp.ask_agent.heartbeat_failed",
                data={"run_id": run_id},
                exc_info=True,
            )
            renewed = False
        if not renewed:
            if not execution.done():
                execution.cancel()
            return


async def _execute_run(
    context: AgentMcpRequestContext,
    *,
    run_id: str,
    message: str,
    conversation_id: str | None,
) -> dict[str, Any]:
    """Keep ownership live while detached work executes; stop work when ownership is lost."""
    execution = asyncio.create_task(
        _execute_owned_run(
            context,
            run_id=run_id,
            message=message,
            conversation_id=conversation_id,
        )
    )
    heartbeat = asyncio.create_task(_keep_run_lease(run_id, execution))
    try:
        return await execution
    except asyncio.CancelledError:
        current = asyncio.current_task()
        if current is not None and current.cancelling():
            raise
        result = {"conversation_id": conversation_id, "error": UNCERTAIN_RUN_ERROR, "completion_uncertain": True}
        try:
            await finish_run(run_id=run_id, status="failed", conversation_id=conversation_id, result=result)
        except Exception:
            logger.error(
                "Agent MCP lease loss could not be recorded",
                event="agent_mcp.ask_agent.record_failed",
                data={"run_id": run_id},
                exc_info=True,
            )
        return {"run_id": run_id, "status": "failed", **result}
    finally:
        heartbeat.cancel()
        await asyncio.gather(heartbeat, return_exceptions=True)


async def _execute_owned_run(
    context: AgentMcpRequestContext,
    *,
    run_id: str,
    message: str,
    conversation_id: str | None,
) -> dict[str, Any]:
    """Run one agent turn as the grant's user and record its outcome. Never raises."""

    status: str = "failed"
    result: dict[str, Any]
    try:
        user = await delegated_user(grant_id=context.grant_id, user_id=context.grant_user_id, tenant=context.tenant)
        request = BaseAgentRequest(
            message=message,
            conversation_id=conversation_id,
            message_id=run_id,
            automated=False,
            stream=False,
        )
        request._non_interactive_client = True
        response = await execute_agent_chat(
            request=request,
            id=context.agent_id,
            current_user=user.principal,
            credentials=HTTPAuthorizationCredentials(scheme="Bearer", credentials=user.access_token),
        )
        if not isinstance(response, dict):
            result = {"conversation_id": conversation_id, "error": "The agent returned an unexpected response."}
        else:
            error = response.get("error")
            conversation_id = response.get("conversation_id") or conversation_id
            result = {
                "conversation_id": conversation_id,
                "answer": response.get("assistant_message") or "",
                "run_status": response.get("run_status"),
                "artifacts": _jsonable(response.get("artifacts") or []),
                "error": _jsonable(error) if error else None,
            }
            status = "failed" if error else "completed"
    except UpstreamDelegationError as exc:
        result = {"conversation_id": conversation_id, "error": exc.description, "reconnect": exc.reconnect}
    except HTTPException as exc:
        # Raises converted from an object ``detail`` keep it as ``legacy_detail``; those still read as the generic text.
        shown = exc.legacy_detail if isinstance(exc, ApiError) and exc.legacy_detail is not None else exc.detail
        detail = shown if isinstance(shown, str) else "The agent could not run this request."
        result = {"conversation_id": conversation_id, "error": redact_text(detail, max_chars=1000)}
    except Exception as exc:  # noqa: BLE001 - the run is detached; the client only ever sees a generic failure.
        logger.error(
            f"Agent MCP ask_agent run failed: {redact_text(str(exc), max_chars=500)}",
            event="agent_mcp.ask_agent.failed",
            data={"run_id": run_id, "agent_id": context.agent_id, "tenant": context.tenant},
            exc_info=True,
        )
        result = {"conversation_id": conversation_id, "error": "The agent run failed due to an internal error."}
    try:
        recorded = await finish_run(
            run_id=run_id,
            status="completed" if status == "completed" else "failed",
            conversation_id=result.get("conversation_id"),
            result=result,
        )
        if not recorded:
            return {
                "run_id": run_id,
                "status": "failed",
                "conversation_id": conversation_id,
                "error": UNCERTAIN_RUN_ERROR,
                "completion_uncertain": True,
            }
    except Exception as exc:  # noqa: BLE001 - the in-process waiter still gets the result.
        logger.error(
            f"Agent MCP run {run_id} could not be recorded: {type(exc).__name__}",
            event="agent_mcp.ask_agent.record_failed",
            data={"run_id": run_id, "tenant": context.tenant},
            exc_info=True,
        )
    return {"run_id": run_id, "status": status, **result}


async def _wait_for_run(context: AgentMcpRequestContext, run_id: str) -> dict[str, Any]:
    # Authorize against the caller's tenant and grant before consulting the process-wide task cache.
    run = await get_run(run_id=run_id, grant_id=context.grant_id)
    if run is None:
        raise AgentMcpToolError("Unknown run_id for this connection.")
    task = _local_runs.tasks.get(run_id)
    if task is not None:
        done, _pending = await asyncio.wait({task}, timeout=RUN_WAIT_SECONDS)
        if done:
            return task.result()
    else:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + RUN_WAIT_SECONDS
        while True:
            if run.status != "running" or run.stale or loop.time() + _RUN_POLL_SECONDS > deadline:
                return _run_payload(run)
            await asyncio.sleep(_RUN_POLL_SECONDS)
            run = await get_run(run_id=run_id, grant_id=context.grant_id)
            if run is None:
                raise AgentMcpToolError("Unknown run_id for this connection.")
    run = await get_run(run_id=run_id, grant_id=context.grant_id)
    if run is None:
        raise AgentMcpToolError("Unknown run_id for this connection.")
    return _run_payload(run)


async def _ask_agent(context: AgentMcpRequestContext, arguments: dict[str, Any]) -> dict[str, Any]:
    message: str = arguments["message"]
    conversation_id: str | None = arguments.get("conversation_id")
    run, created = await start_or_reuse_run(
        grant_id=context.grant_id,
        request_key=run_request_key(
            conversation_id=conversation_id, message=message, request_id=arguments.get("request_id")
        ),
        conversation_id=conversation_id,
    )
    if not created:
        logger.info(
            "Agent MCP ask_agent reused an existing run",
            event="agent_mcp.ask_agent.reused",
            data={"run_id": run.id, "status": run.status, "grant_id": context.grant_id},
        )
        return await _wait_for_run(context, run.id) if run.status == "running" else _run_payload(run)

    # Detached from this HTTP request: the turn keeps going if the client times out, and a later get_agent_run
    # (on any instance) reads the recorded result.
    task = asyncio.create_task(
        _execute_run(context, run_id=run.id, message=message, conversation_id=conversation_id),
        name=f"agent-mcp-run-{run.id}",
    )
    _local_runs.tasks[run.id] = task
    task.add_done_callback(lambda _task, run_id=run.id: _local_runs.tasks.pop(run_id, None))
    return await _wait_for_run(context, run.id)


async def _get_agent_run(context: AgentMcpRequestContext, arguments: dict[str, Any]) -> dict[str, Any]:
    return await _wait_for_run(context, str(arguments["run_id"]))


ToolHandler = Callable[[AgentMcpRequestContext, dict[str, Any]], Awaitable[dict[str, Any]]]

TOOL_HANDLERS: dict[str, ToolHandler] = {
    "get_prompt": _get_prompt,
    "list_skills": _list_skills,
    "get_skill": _get_skill,
    "list_knowledgebases": _list_knowledgebases,
    "search_knowledgebase": _search_knowledgebase,
    "read_knowledgebase_document": _read_knowledgebase_document,
    "ask_agent": _ask_agent,
    GET_AGENT_RUN_TOOL: _get_agent_run,  # type: ignore[dict-item]
}
