"""Strict renderer for tenant-authored dynamic prompt templates."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Literal

from jinja2 import StrictUndefined, meta, nodes
from jinja2.exceptions import TemplateError
from jinja2.sandbox import SandboxedEnvironment
from pydantic import BaseModel, ConfigDict

from framework.context.tool_context import get_user_id
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext
from framework.logging.enhanced_logger import get_logger
from framework.prompts.errors import PromptBlockContractError

if TYPE_CHECKING:
    from framework.database.base import PromptBlockDefinition

logger = get_logger()


class PromptTemplateInput(BaseModel):
    """One input a tenant-authored dynamic prompt template may reference."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    placeholder: str
    description: str
    availability: Literal["always", "contextual"]
    sensitive: bool


USER_PROMPT_TEMPLATE_INPUTS: tuple[PromptTemplateInput, ...] = (
    PromptTemplateInput(
        name="agent_name",
        placeholder="{{ agent_name }}",
        description="Canonical runtime name of the selected agent.",
        availability="always",
        sensitive=False,
    ),
    PromptTemplateInput(
        name="tenant_name",
        placeholder="{{ tenant_name }}",
        description="Current user's company or tenant display name.",
        availability="contextual",
        sensitive=True,
    ),
    PromptTemplateInput(
        name="user_id",
        placeholder="{{ user_id }}",
        description="Authenticated user's canonical subject identifier.",
        availability="always",
        sensitive=True,
    ),
    PromptTemplateInput(
        name="client_timezone",
        placeholder="{{ client_timezone }}",
        description="Client timezone supplied for the current request.",
        availability="contextual",
        sensitive=False,
    ),
    PromptTemplateInput(
        name="user_name",
        placeholder="{{ user_name }}",
        description="Current user's display name.",
        availability="contextual",
        sensitive=True,
    ),
    PromptTemplateInput(
        name="user_email",
        placeholder="{{ user_email }}",
        description="Current user's email address.",
        availability="contextual",
        sensitive=True,
    ),
)
USER_PROMPT_TEMPLATE_VARIABLES = frozenset(item.name for item in USER_PROMPT_TEMPLATE_INPUTS)
_CONTEXTUAL_TEMPLATE_INPUT_NAMES = frozenset(
    item.name for item in USER_PROMPT_TEMPLATE_INPUTS if item.availability == "contextual"
)
_ALLOWED_NODE_TYPES = (nodes.Template, nodes.Output, nodes.TemplateData, nodes.Name, nodes.Const)
_MAX_TEMPLATE_SOURCE_CHARS = 32_768
_MAX_RENDERED_TEMPLATE_CHARS = 65_536
_MAX_TEMPLATE_VALUE_CHARS = 4_096
_ENVIRONMENT = SandboxedEnvironment(undefined=StrictUndefined, autoescape=False)
_ENVIRONMENT.filters.clear()
_ENVIRONMENT.globals.clear()
_ENVIRONMENT.tests.clear()


def validate_user_prompt_template(source: str) -> set[str]:
    if not isinstance(source, str) or not source.strip():
        raise PromptBlockContractError("Prompt template body must be a non-blank string")
    if len(source) > _MAX_TEMPLATE_SOURCE_CHARS:
        raise PromptBlockContractError(f"Prompt template body exceeds {_MAX_TEMPLATE_SOURCE_CHARS} characters")
    try:
        parsed = _ENVIRONMENT.parse(source)
    except TemplateError as exc:
        raise PromptBlockContractError(f"Invalid prompt template: {exc}") from exc
    for node in parsed.find_all(nodes.Node):
        if not isinstance(node, _ALLOWED_NODE_TYPES):
            raise PromptBlockContractError(f"Prompt templates cannot use {type(node).__name__}")
    variables = meta.find_undeclared_variables(parsed)
    unavailable = sorted(variables - USER_PROMPT_TEMPLATE_VARIABLES)
    if unavailable:
        raise PromptBlockContractError(f"Unknown prompt template variables: {unavailable}")
    return variables


def _escape_template_value(value: str) -> str:
    """Neutralize prompt-tag injection only: prose like ``O'Brien`` or ``AT&T`` stays verbatim."""
    return value.replace("<", "&lt;").replace(">", "&gt;")


def render_user_prompt_template(source: str, values: Mapping[str, Any]) -> str:
    variables = validate_user_prompt_template(source)
    missing = sorted(name for name in variables if name not in values or values[name] is None)
    missing_required = [name for name in missing if name not in _CONTEXTUAL_TEMPLATE_INPUT_NAMES]
    if missing_required:
        raise PromptBlockContractError(f"Missing prompt template variables: {missing_required}")
    if missing:
        # Contextual inputs (user profile fields, client timezone) are absent
        # on some requests by contract; render them empty rather than failing
        # a valid authored template.
        logger.warning(
            f"Contextual prompt template inputs absent; rendering empty: {missing}",
            event="prompt_templates.contextual_inputs_absent",
            data={"input_names": missing},
        )
    try:
        safe_values: dict[str, str] = {}
        for name in variables:
            value = "" if name in missing else str(values[name])
            if len(value) > _MAX_TEMPLATE_VALUE_CHARS:
                raise PromptBlockContractError(
                    f"Prompt template variable {name!r} exceeds {_MAX_TEMPLATE_VALUE_CHARS} characters"
                )
            safe_values[name] = _escape_template_value(value)
        rendered = _ENVIRONMENT.from_string(source).render(safe_values)
    except TemplateError as exc:
        raise PromptBlockContractError(f"Prompt template rendering failed: {exc}") from exc
    if not rendered.strip():
        raise PromptBlockContractError("Prompt template rendered blank content")
    if len(rendered) > _MAX_RENDERED_TEMPLATE_CHARS:
        raise PromptBlockContractError(f"Rendered prompt template exceeds {_MAX_RENDERED_TEMPLATE_CHARS} characters")
    return rendered


def prompt_template_values(*, agent_name: str, request_context: RuntimeContext) -> dict[str, str | None]:
    """Return the raw values available to tenant-authored templates; ``None`` marks an absent contextual input.

    Delegated agents receive no user identity, so a template that requires ``user_id`` fails to render for them.
    ``render_user_prompt_template`` escapes values when it renders.
    """

    delegated = request_context.agent_invocation_mode is AgentInvocationMode.DELEGATED

    return {
        "agent_name": agent_name,
        "tenant_name": None if delegated else request_context.user_company,
        "user_id": None if delegated else get_user_id(),
        "client_timezone": None if delegated else request_context.user_timezone,
        "user_name": None if delegated else request_context.user_name,
        "user_email": None if delegated else request_context.user_email,
    }


def render_prompt_block_templates(
    overrides: Mapping[str, PromptBlockDefinition],
    *,
    agent_name: str,
    request_context: RuntimeContext,
) -> dict[str, PromptBlockDefinition]:
    """Return the overrides with each dynamic template body rendered for ``agent_name``."""
    values = prompt_template_values(agent_name=agent_name, request_context=request_context)
    return {
        block_id: (
            override.model_copy(update={"body": render_user_prompt_template(override.body, values)})
            if override.type == "dynamic" and override.body is not None
            else override
        )
        for block_id, override in overrides.items()
    }


def render_runtime_prompt_block_bodies(
    blocks: list[PromptBlockDefinition],
    *,
    rendered_overrides: Mapping[str, PromptBlockDefinition],
    agent_name: str,
    request_context: RuntimeContext,
) -> list[PromptBlockDefinition]:
    """Return DB runtime prompt blocks with their bodies rendered exactly once for the consuming agent.

    A block with an already-rendered dynamic override takes that body;
    every other dynamic body is treated as a raw authored template and
    rendered with this agent's values.
    """
    values = prompt_template_values(agent_name=agent_name, request_context=request_context)
    rendered: list[PromptBlockDefinition] = []
    for block in blocks:
        override = rendered_overrides.get(block.name)
        if override is not None and override.body is not None:
            rendered.append(block.model_copy(update={"body": override.body}))
        elif block.type == "dynamic" and block.body is not None:
            rendered.append(block.model_copy(update={"body": render_user_prompt_template(block.body, values)}))
        else:
            rendered.append(block)
    return rendered


__all__ = [
    "PromptTemplateInput",
    "USER_PROMPT_TEMPLATE_VARIABLES",
    "USER_PROMPT_TEMPLATE_INPUTS",
    "prompt_template_values",
    "render_prompt_block_templates",
    "render_runtime_prompt_block_bodies",
    "render_user_prompt_template",
    "validate_user_prompt_template",
]
