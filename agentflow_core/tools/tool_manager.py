"""Per-agent registry of tools and sub-agents, their approval/timeout overrides, workspace argument locks and
LLM-facing definitions."""

from __future__ import annotations

import copy
import re
from typing import TYPE_CHECKING, Any

from typing_extensions import TypeIs

from agentflow_core.approval_config import ApprovalConfig, validate_approval_timeout_seconds
from agentflow_core.execution.executable import Executable
from agentflow_core.execution_contract import ExecutionType
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import exception_log_data
from agentflow_core.tools.argument_locks import ArgumentOwner, WorkspaceOnly, configured_locked_arguments

if TYPE_CHECKING:
    from agentflow_core.approval_config import ApprovalConfig

logger = get_logger()

_LLM_TOOL_NAME_PATTERN = re.compile(r"^[a-zA-Z0-9_-]+$")
_LLM_TOOL_NAME_INVALID_CHARS = re.compile(r"[^a-zA-Z0-9_-]+")
_MAX_LLM_TOOL_NAME_LENGTH = 64


def _argument_owner(tool: Executable) -> ArgumentOwner | None:
    """The tool as an argument owner when it has a parameter model (a ``Tool`` or ``SubAgent``), else ``None``."""
    return tool if _has_parameter_model(tool) else None


def _has_parameter_model(tool: object) -> TypeIs[ArgumentOwner]:
    # Looks the method up without evaluating ``args_schema``, which a sub-agent builds on first access.
    return callable(getattr(tool, "parameters_schema_without", None))


def _registered_tool_id(tool: Executable) -> str:
    """The non-empty ``id`` a registered tool or sub-agent exposes (``Executable`` itself declares none)."""
    tool_id = getattr(tool, "id", None)
    if not tool_id:
        raise ValueError(f"Executable '{tool.name}' must expose a non-empty 'id' attribute")
    return tool_id


class ToolManager:
    """Manages the registration and retrieval of tools (and sub-agents) for an agent.

    Sub-agents are stored here as registry entries alongside tools. The
    distinguishing discriminator is ``entry.role`` (``ExecutionType.TOOL`` vs
    ``ExecutionType.SUB_AGENT``); callers that need to dispatch differently
    (e.g. ``ToolExecutor``) branch on that role instead of maintaining a
    parallel ``sub_agents`` dict.
    """

    def __init__(self, agent_name: str):
        """
        Initializes the ToolManager.

        Args:
            agent_name: The name of the agent this manager belongs to (for logging).
        """
        self._tools_by_id: dict[str, Executable] = {}
        self._tools_by_name: dict[str, Executable] = {}
        self.agent_name = agent_name
        self.logger = logger
        # Cached OpenAI tool definitions — invalidated on register/remove.
        self._tools_cache: list[dict[str, Any]] | None = None
        # Maps model-facing safe function names back to internal tool/sub-agent names.
        self._llm_tool_name_map: dict[str, str] | None = None
        self._llm_tool_name_aliases: dict[str, str] | None = None
        # Per-agent approval overrides from agent_tools.config.
        # Keyed by tool name. None value = explicitly disabled (override tool default to OFF).
        self._approval_overrides: dict[str, ApprovalConfig | None] = {}
        # Per-agent sandbox execution timeout overrides from agent_tools.config.
        self._execution_timeout_overrides: dict[str, float] = {}
        # Workspace argument locks from tools.configuration, keyed by tool name; only tools with a lock appear.
        self._locked_arguments: dict[str, dict[str, Any]] = {}

    def fork(self) -> ToolManager:
        """Copy registry and policy maps without copying executable objects."""
        manager = copy.copy(self)
        manager._tools_by_id = dict(self._tools_by_id)
        manager._tools_by_name = dict(self._tools_by_name)
        manager._approval_overrides = dict(self._approval_overrides)
        manager._execution_timeout_overrides = dict(self._execution_timeout_overrides)
        manager._locked_arguments = dict(self._locked_arguments)
        manager._tools_cache = None
        manager._llm_tool_name_map = None
        manager._llm_tool_name_aliases = None
        return manager

    def _apply_approval_setting(self, tool_name: str, cfg: dict[str, Any]) -> None:
        """Apply a config's ``require_approval`` / ``approval_timeout`` as this agent's approval override."""

        if "require_approval" not in cfg:
            return
        require_approval = cfg["require_approval"]
        if not isinstance(require_approval, bool):
            raise ValueError("require_approval must be a boolean")
        if require_approval:
            timeout = validate_approval_timeout_seconds(cfg.get("approval_timeout"))
            default = getattr(self._tools_by_name.get(tool_name), "approval_config", None)
            policy = default if isinstance(default, ApprovalConfig) else ApprovalConfig()
            changes: dict[str, bool | int] = {"enabled": True}
            if timeout is not None:
                changes["timeout_seconds"] = timeout
            self.set_approval_override(tool_name, policy.model_copy(update=changes))
        else:
            self.set_approval_override(tool_name, None)

    def apply_catalog_policies(self, agent_id: str, rows) -> None:
        for row in rows:
            tool_name = str(row.name)
            try:
                cfg = {} if row.configuration is None else row.configuration
                if not isinstance(cfg, dict):
                    raise ValueError("tool catalog configuration must be an object")
                self._apply_approval_setting(tool_name, cfg)
                self.set_locked_arguments(
                    tool_name, configured_locked_arguments(_argument_owner(self._tools_by_name[tool_name]), cfg)
                )
            except Exception as e:  # noqa: BLE001 — invalid policy data must fail closed per tool.
                self.remove_tool(tool_name)
                self.logger.error(
                    "Disabled tool because its catalog config is invalid",
                    event="tool.manager.catalog_config_invalid",
                    data={"tool_name": tool_name, "agent_id": agent_id, **exception_log_data(e)},
                    exc_info=True,
                )

    def replace_assignment_policy(self, agent_id: str, tool_name: str, config: dict[str, Any]) -> None:
        self._approval_overrides.pop(tool_name, None)
        self.clear_execution_timeout_override(tool_name)
        self.apply_assignment_policies(agent_id, {tool_name: config})

    def apply_assignment_policies(self, agent_id: str, tool_configs: dict[str, Any]) -> None:
        for tool_name, cfg in tool_configs.items():
            try:
                if not isinstance(cfg, dict):
                    raise ValueError("tool config must be an object")
                self._apply_approval_setting(tool_name, cfg)
                if "execution_timeout" in cfg:
                    timeout = cfg["execution_timeout"]
                    if timeout is None:
                        self.clear_execution_timeout_override(tool_name)
                    else:
                        self.set_execution_timeout_override(tool_name, timeout)
            except Exception as e:  # noqa: BLE001 — invalid policy data must fail closed per tool
                self.remove_tool(tool_name)
                self.logger.error(
                    "Disabled tool because its assignment config is invalid",
                    event="tool.manager.assignment_config_invalid",
                    data={"tool_name": tool_name, "agent_id": agent_id, **exception_log_data(e)},
                    exc_info=True,
                )

    def set_approval_override(self, tool_name: str, config: ApprovalConfig | None) -> None:
        """Set a per-agent approval override for a tool."""
        self._approval_overrides[tool_name] = config

    def has_approval_override(self, tool_name: str) -> bool:
        """Check if a per-agent approval override exists for a tool."""
        return tool_name in self._approval_overrides

    def get_approval_override(self, tool_name: str) -> ApprovalConfig | None:
        """Get the per-agent approval override for a tool.

        Returns ApprovalConfig when approval is enabled, or None when
        explicitly disabled. Raises KeyError if no override exists —
        call has_approval_override first.
        """
        return self._approval_overrides[tool_name]

    def get_effective_approval_config(self, tool_name: str) -> ApprovalConfig | None:
        """Get the approval config for a tool, checking per-agent overrides first.

        Returns the per-agent override if set, otherwise falls back to the
        executable's own approval_config (decorator default for tools and
        sub-agents).
        """
        if tool_name in self._approval_overrides:
            return self._approval_overrides[tool_name]
        entry = self._tools_by_name.get(tool_name)
        if entry is None:
            return None
        return getattr(entry, "approval_config", None)

    def set_locked_arguments(self, tool_name: str, locked_arguments: dict[str, Any]) -> None:
        """Set the workspace's validated argument locks for a tool; an empty map clears them."""
        if locked_arguments:
            self._locked_arguments[tool_name] = locked_arguments
        else:
            self._locked_arguments.pop(tool_name, None)
        self._tools_cache = None

    def get_locked_arguments(self, tool_name: str) -> dict[str, Any]:
        """The workspace's locked argument values for a tool; empty when it has none."""
        return self._locked_arguments.get(tool_name, {})

    def set_execution_timeout_override(self, tool_name: str, timeout_seconds: float) -> None:
        """Set a per-agent secure-execution timeout override for a tool."""
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int | float) or timeout_seconds <= 0:
            raise ValueError("execution_timeout must be a positive number")
        self._execution_timeout_overrides[tool_name] = float(timeout_seconds)

    def clear_execution_timeout_override(self, tool_name: str) -> None:
        """Clear a per-agent secure-execution timeout override."""
        self._execution_timeout_overrides.pop(tool_name, None)

    def has_execution_timeout_override(self, tool_name: str) -> bool:
        """Check if a per-agent execution timeout override exists for a tool."""
        return tool_name in self._execution_timeout_overrides

    def get_execution_timeout_override(self, tool_name: str) -> float:
        """Get the per-agent execution timeout override for a tool."""
        return self._execution_timeout_overrides[tool_name]

    def get_effective_execution_timeout(self, tool_name: str) -> float | None:
        """Get the secure-execution timeout for a tool, checking overrides first."""
        if tool_name in self._execution_timeout_overrides:
            return self._execution_timeout_overrides[tool_name]
        entry = self._tools_by_name.get(tool_name)
        if entry is None:
            return None
        raw_timeout = getattr(entry, "execution_timeout", None)
        if raw_timeout is None:
            return None
        return float(raw_timeout)

    def register_tool(self, tool_instance: Executable):
        """
        Registers a pre-instantiated tool or sub-agent for the agent.

        Accepts any ``Executable`` that exposes the tool-protocol surface
        (``id``, ``name``, ``description``, ``role``, ``get_tool_definition``,
        ``input_schema_openai``, ``run``). Both ``Tool`` and ``SubAgent``
        satisfy this.

        Uniqueness check should be performed by the caller (e.g., Agent).
        """
        if not isinstance(tool_instance, Executable):
            raise TypeError(f"Expected an Executable (Tool or SubAgent) instance, got {type(tool_instance)}")

        tool_name = tool_instance.name
        tool_id = _registered_tool_id(tool_instance)

        existing = self._tools_by_name.get(tool_name)
        if existing is not None and getattr(existing, "id", None) != tool_id:
            raise ValueError(
                f"Duplicate tool name '{tool_name}' for agent '{self.agent_name}'. "
                f"Existing ID: {getattr(existing, 'id', None)}, new ID: {tool_id}"
            )
        existing_by_id = self._tools_by_id.get(tool_id)
        if existing_by_id is not None and existing_by_id.name != tool_name:
            raise ValueError(
                f"Duplicate tool ID '{tool_id}' for agent '{self.agent_name}'. "
                f"Existing name: {existing_by_id.name}, new name: {tool_name}"
            )

        # Invalidate cached definitions only after validation succeeds.
        self._tools_cache = None
        self._llm_tool_name_map = None
        self._llm_tool_name_aliases = None

        # Store by ID (primary storage) and name (secondary index).
        self._tools_by_id[tool_id] = tool_instance
        self._tools_by_name[tool_name] = tool_instance

        # Only log at debug level - batch summary logged elsewhere
        self.logger.debug(
            f"Registered '{tool_name}' (ID: {tool_id}, Role: {tool_instance.role}) "
            f"for agent '{self.agent_name}'. Total: {len(self._tools_by_id)}",
            agent=self.agent_name,
            tool=tool_name,
        )

    def replace_tool(self, tool_instance: Executable) -> None:
        """Replace a tool by name or ID, restoring the old tool if registration fails."""
        tool_id = getattr(tool_instance, "id", None)
        existing = self._tools_by_name.get(tool_instance.name) or (self._tools_by_id.get(tool_id) if tool_id else None)
        if existing is None:
            self.register_tool(tool_instance)
            return

        approval_override_present = existing.name in self._approval_overrides
        approval_override = self._approval_overrides.get(existing.name)
        timeout_override = self._execution_timeout_overrides.get(existing.name)
        locked_arguments = self._locked_arguments.get(existing.name)
        existing_id = _registered_tool_id(existing)
        self.remove_tool(existing.name)
        try:
            self.register_tool(tool_instance)
        except Exception:
            self._tools_by_id[existing_id] = existing
            self._tools_by_name[existing.name] = existing
            if approval_override_present:
                self._approval_overrides[existing.name] = approval_override
            if timeout_override is not None:
                self._execution_timeout_overrides[existing.name] = timeout_override
            if locked_arguments is not None:
                self._locked_arguments[existing.name] = locked_arguments
            self._tools_cache = None
            self._llm_tool_name_map = None
            self._llm_tool_name_aliases = None
            raise
        if approval_override_present:
            self._approval_overrides[tool_instance.name] = approval_override
        if timeout_override is not None:
            self._execution_timeout_overrides[tool_instance.name] = timeout_override
        if locked_arguments is not None:
            self._locked_arguments[tool_instance.name] = locked_arguments

    def list_tools(self, format: str = "openai") -> list[Any]:
        """List available tools in the specified format.

        When ``format == "openai"`` and no filter is applied, returns the
        cached tool-definition list to avoid rebuilding per request.
        """
        if format == "openai":
            return self.get_openai_tools()
        return self._format_tools(list(self._tools_by_id.values()), format=format)

    def get_tool(self, tool_name: str) -> Executable | None:
        """Retrieves a registered tool or sub-agent by name."""
        return self._tools_by_name.get(tool_name) or self._tools_by_name.get(self.resolve_tool_name(tool_name))

    def get_tool_by_id(self, tool_id: str) -> Executable | None:
        """Retrieves a registered tool or sub-agent by ID."""
        return self._tools_by_id.get(tool_id)

    def has_tool_id(self, tool_id: str) -> bool:
        """Check if a tool with the given ID is already registered."""
        return self.get_tool_by_id(tool_id) is not None

    def iter_sub_agents(self) -> list[Executable]:
        """Return registered entries whose role is ``SUB_AGENT``.

        Used by ``Agent`` to project a sub-agent view over the unified
        registry without keeping a parallel dict.
        """
        return [entry for entry in self._tools_by_id.values() if entry.role == ExecutionType.SUB_AGENT]

    @staticmethod
    def _sorted_tool_list(tools: list[Executable]) -> list[Executable]:
        """Return a deterministic order for LLM-facing definitions."""
        return sorted(tools, key=lambda tool: (tool.name, getattr(tool, "id", "")))

    @staticmethod
    def _is_valid_llm_tool_name(name: str) -> bool:
        return _LLM_TOOL_NAME_PATTERN.fullmatch(name) is not None and len(name) <= _MAX_LLM_TOOL_NAME_LENGTH

    @staticmethod
    def _llm_alias_suffix(tool: Executable) -> str:
        suffix_source = str(getattr(tool, "id", "") or tool.name)
        return _LLM_TOOL_NAME_INVALID_CHARS.sub("_", suffix_source).strip("_")[:8] or "alias"

    @classmethod
    def _candidate_llm_tool_name(cls, tool: Executable) -> str:
        """Return a provider-valid function name for LLM tool schemas."""
        name = tool.name
        if cls._is_valid_llm_tool_name(name):
            return name

        safe_base = _LLM_TOOL_NAME_INVALID_CHARS.sub("_", name).strip("_") or "tool"
        suffix = cls._llm_alias_suffix(tool)
        max_base_length = _MAX_LLM_TOOL_NAME_LENGTH - len(suffix) - 1
        return f"{safe_base[:max_base_length].strip('_') or 'tool'}_{suffix}"

    def _tool_definition_for_cache(self, tool: Executable) -> dict[str, Any]:
        """Build the LLM-facing definition with the model-safe alias name.

        ``Tool``/``SubAgent`` expose ``_tool_definition`` as a cached dict
        built from immutable inputs. Public Executable-like implementations
        may only expose ``get_tool_definition()``, so preserve that fallback.
        This rebuilds only the two container levels it rewrites — the outer
        dict and the ``function`` sub-dict — and shares the immutable
        ``parameters`` schema by reference, so the tool's shared cached
        definition is never mutated. No deepcopy: the parameter schema is
        by-construction immutable and treated read-only by every downstream
        consumer (the LLM request path and the identity-keyed caches in
        ``litellm_service``). A tool with workspace argument locks carries the
        tool's cached schema variant that leaves the locked arguments out.
        """
        definition = getattr(tool, "_tool_definition", None)
        if not isinstance(definition, dict):
            get_definition = getattr(tool, "get_tool_definition", None)
            if callable(get_definition):
                definition = get_definition()
        if not isinstance(definition, dict):
            raise TypeError(
                f"Tool '{getattr(tool, 'name', tool)}' has no dict tool definition (got {type(definition).__name__})"
            )
        function = definition.get("function")
        if not isinstance(function, dict):
            return dict(definition)
        function = {**function, "name": self._llm_tool_alias_for_tool(tool)}
        owner = _argument_owner(tool)
        hidden = set(self._locked_arguments.get(tool.name, {}))
        schema = getattr(owner, "args_schema", None)
        if schema is not None:
            hidden.update(name for name, field in schema.model_fields.items() if WorkspaceOnly in field.metadata)
        if hidden:
            if owner is None:  # Locks are only ever configured on an argument owner (configured_locked_arguments).
                raise TypeError(f"Tool '{tool.name}' carries locked arguments but has no parameter model")
            function["parameters"] = owner.parameters_schema_without(frozenset(hidden))
        return {**definition, "function": function}

    def _build_llm_tool_name_map(self) -> dict[str, str]:
        """Build model-facing alias -> runtime tool-name mapping."""
        if self._llm_tool_name_map is not None:
            return self._llm_tool_name_map
        mapping: dict[str, str] = {}
        aliases: dict[str, str] = {}
        # Valid provider names claim their native names first. Invalid display
        # names then get deterministic aliases that cannot collide with them.
        tools = sorted(
            self._tools_by_id.values(),
            key=lambda tool: (not self._is_valid_llm_tool_name(tool.name), tool.name, getattr(tool, "id", "")),
        )
        for tool in tools:
            alias = self._candidate_llm_tool_name(tool)
            if alias in mapping and mapping[alias] != tool.name:
                suffix = self._llm_alias_suffix(tool)
                base = alias[: _MAX_LLM_TOOL_NAME_LENGTH - len(suffix) - 1].strip("_") or "tool"
                alias = f"{base}_{suffix}"
                counter = 2
                while alias in mapping and mapping[alias] != tool.name:
                    counter_suffix = f"_{counter}"
                    alias = f"{base[: _MAX_LLM_TOOL_NAME_LENGTH - len(counter_suffix)]}{counter_suffix}"
                    counter += 1
            mapping[alias] = tool.name
            aliases[tool.name] = alias
        self._llm_tool_name_map = mapping
        self._llm_tool_name_aliases = aliases
        return mapping

    def _llm_tool_alias_for_tool(self, tool: Executable) -> str:
        self._build_llm_tool_name_map()
        assert self._llm_tool_name_aliases is not None
        return self._llm_tool_name_aliases[tool.name]

    def resolve_tool_name(self, tool_name: str) -> str:
        """Resolve a model-facing function name back to the registered tool name."""
        return self._build_llm_tool_name_map().get(tool_name, tool_name)

    def with_advertised_tool_names(self, message: dict[str, Any]) -> dict[str, Any]:
        """``message`` with each tool call named as its registered tool is advertised to the model.

        Stored calls keep the runtime name. A runtime name that is not a valid provider function name is
        advertised under an alias, and a replayed call must use that alias to pair with the tool definition.
        """
        calls = message.get("tool_calls")
        if not isinstance(calls, list):
            return message
        self._build_llm_tool_name_map()
        assert self._llm_tool_name_aliases is not None
        projected: list[Any] = []
        for call in calls:
            function = call.get("function") if isinstance(call, dict) else None
            if not isinstance(function, dict) or not isinstance(function.get("name"), str):
                projected.append(call)
                continue
            alias = self._llm_tool_name_aliases.get(function["name"], function["name"])
            projected.append(call if alias == function["name"] else {**call, "function": {**function, "name": alias}})
        return {**message, "tool_calls": projected} if projected != calls else message

    def get_openai_tools(self) -> list[dict[str, Any]]:
        """Return the cached OpenAI-format tool definitions (by reference).

        The cached list and its nested schema dicts are read-only for every
        consumer (the LLM request path passes them through unchanged). Returning
        a stable object lets the Responses and Anthropic adapters reuse their
        converted schemas across turns. Registration and removal invalidate the cache.
        """
        if self._tools_cache is not None:
            return self._tools_cache
        logger.debug(f"get_openai_tools called for '{self.agent_name}': {len(self._tools_by_id)} tools available")
        self._tools_cache = [
            self._tool_definition_for_cache(tool) for tool in self._sorted_tool_list(list(self._tools_by_id.values()))
        ]
        return self._tools_cache

    def get_filtered_tools(self, tool_filter: list[str] | None = None, format: str = "openai") -> list[Any]:
        """
        Get tools filtered by provided tool names/IDs.

        Args:
            tool_filter: List of tool names or IDs to include. If None, returns all tools.
            format: Format to return tools in ("openai", "names", "objects")

        Returns:
            List of filtered tools in the specified format
        """
        if tool_filter is None:
            return self.list_tools(format=format)

        filter_set = set(tool_filter)
        filtered_tools = [
            tool
            for tool in self._tools_by_id.values()
            if tool.name in filter_set or getattr(tool, "id", None) in filter_set
        ]

        if tool_filter:
            self.logger.debug(
                f"Filtered tools for agent '{self.agent_name}': "
                f"{len(filtered_tools)}/{len(self._tools_by_id)} tools selected",
                agent=self.agent_name,
                data={
                    "tool_filter": tool_filter,
                    "selected_count": len(filtered_tools),
                    "total_count": len(self._tools_by_id),
                },
            )

        return self._format_tools(filtered_tools, format=format)

    def unresolved_tool_filter_entries(self, tool_filter: list[str]) -> list[str]:
        """Return selected-tool entries that do not match a registered tool name or id."""
        available_selectors: set[str] = set()
        for tool in self._tools_by_id.values():
            available_selectors.add(tool.name)
            tool_id = getattr(tool, "id", None)
            if isinstance(tool_id, str) and tool_id:
                available_selectors.add(tool_id)

        unresolved: list[str] = []
        seen: set[str] = set()
        for entry in tool_filter:
            if entry not in available_selectors and entry not in seen:
                unresolved.append(entry)
                seen.add(entry)
        return unresolved

    def _format_tools(self, tools: list[Executable], *, format: str) -> list[Any]:
        """Shared formatter used by list_tools and get_filtered_tools.

        The uncached OpenAI path (filtered results) builds fresh definitions on
        every call; the unfiltered cached path lives in ``get_openai_tools``.
        """
        if format == "openai":
            return [self._tool_definition_for_cache(tool) for tool in self._sorted_tool_list(tools)]
        if format == "names":
            return [tool.name for tool in tools]
        if format == "objects":
            return list(tools)
        raise ValueError(f"Unsupported format for tools: {format}")

    def get_filtered_tool_definitions(self, tool_filter: list[str] | None = None) -> list[dict[str, Any]]:
        """
        Get filtered tool definitions for LLM function calling.

        Args:
            tool_filter: List of tool names or IDs to include. If None, returns all tools.

        Returns:
            List of filtered tool definitions in OpenAI function calling format
        """
        return self.get_filtered_tools(tool_filter=tool_filter, format="openai")

    def remove_tool(self, tool_name: str) -> bool:
        """
        Removes a registered tool instance by name.

        Args:
            tool_name: The name of the tool to remove

        Returns:
            True if tool was removed, False if tool was not found
        """
        if tool_name not in self._tools_by_name:
            return False

        removed_tool = self._tools_by_name.pop(tool_name)
        # By object, not by its current ID: a tool whose ID was bound after it was registered is under its older ID.
        self._tools_by_id = {tool_id: tool for tool_id, tool in self._tools_by_id.items() if tool is not removed_tool}
        self._approval_overrides.pop(tool_name, None)
        self._locked_arguments.pop(tool_name, None)
        self._tools_cache = None
        self._llm_tool_name_map = None
        self._llm_tool_name_aliases = None
        self.logger.debug(
            f"Tool '{tool_name}' removed from agent '{self.agent_name}'",
            agent=self.agent_name,
            tool=tool_name,
        )
        return True

    @property
    def tools(self) -> dict[str, Executable]:
        """Returns the dictionary of registered tools (and sub-agents) keyed by name."""
        return self._tools_by_name
