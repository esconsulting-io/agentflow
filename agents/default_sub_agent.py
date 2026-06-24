import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from config.settings import MAIN_AGENT_NAME
from framework.agents.sub_agent import SubAgent
from framework.decorators import sub_agent
from framework.execution.runtime_context import RuntimeContext
from framework.models.enums import IconColor

DEFAULT_SUB_AGENT_ICON = "cpu_chip"
DEFAULT_SUB_AGENT_DISPLAY_COLORS: tuple[str, ...] = tuple(color.value for color in IconColor)

DEFAULT_SUB_AGENT_ROLE = """You are DefaultSubAgent, a general-purpose delegated worker.

The parent agent supplies temporary instructions for each call. Follow those
instructions for the delegated task, use only the tools available in your
runtime tool scope, and return the result to the parent agent.

Execution rules:
- Stay focused on the delegated task; do not broaden scope unless the parent asked for it.
- Use inherited tools only when they materially improve the answer or action.
- Do not call other sub-agents unless they are explicitly exposed in your tool scope.
- Return concise, decision-ready results with any caveats the parent needs to know."""


class DefaultSubAgentInput(BaseModel):
    """Handoff payload for the general-purpose delegate."""

    instructions: str = Field(
        ...,
        description="Temporary system-level instructions for this delegated worker call.",
        min_length=1,
    )
    message: str = Field(
        ...,
        description="The specific task, request, or question to delegate.",
        min_length=1,
    )
    display_name: str | None = Field(
        default=None,
        description="Optional short timeline label for this delegated worker call.",
        min_length=1,
        max_length=80,
    )
    display_color: IconColor | None = Field(
        default=None,
        description=f"Optional timeline color for this delegated worker call. Supported values: "
        f"{', '.join(DEFAULT_SUB_AGENT_DISPLAY_COLORS)}.",
    )
    tool_scope: Literal["parent_tools", "no_tools"] = Field(
        default="parent_tools",
        description=(
            "Tool access for this delegated worker. Use parent_tools to expose the dispatching parent's "
            "plain tools; use no_tools for reasoning-only work."
        ),
    )

    model_config = ConfigDict(extra="forbid")

    @field_validator("instructions", "message")
    @classmethod
    def reject_blank_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value

    @field_validator("display_name")
    @classmethod
    def reject_blank_display_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value.strip():
            raise ValueError("must not be blank")
        if value != value.strip():
            raise ValueError("must not have leading or trailing whitespace")
        return value


def _default_system_prompt(instructions: str) -> str:
    return f"""{DEFAULT_SUB_AGENT_ROLE}

<delegated_instructions>
{instructions.strip()}
</delegated_instructions>"""


def _require_instructions(instructions: str | None) -> str:
    if instructions is None:
        raise ValueError("instructions is required when message is not a structured DefaultSubAgent payload")
    return instructions


def _require_message(message: str | None) -> str:
    if message is None:
        raise ValueError("message is required for DefaultSubAgent")
    return message


@sub_agent(
    agent_id="bb51bde8-27ee-42fe-bf31-477315067b8f",
    parents=[
        MAIN_AGENT_NAME,
        "ResearchAgent",
        "RecordsAgent",
        "EmailsAgent",
        "TasksAgent",
        "MeetingsAgent",
        "SnowflakeAgent",
        "SlackAgent",
    ],
    input_model=DefaultSubAgentInput,
    description="Handles general delegated work with parent-supplied instructions.",
    role=DEFAULT_SUB_AGENT_ROLE,
    icon=DEFAULT_SUB_AGENT_ICON,
    icon_type="heroicon",
    label="Default Sub-Agent",
    verbosity="low",
    require_approval=False,
)
class DefaultSubAgent(SubAgent):
    """General-purpose delegated worker with parent-scoped plain tools."""

    _inherit_parent_tools = True

    async def execute_as_tool(  # type: ignore[override]
        self,
        message: str | None = None,
        instructions: str | None = None,
        tool_scope: Literal["parent_tools", "no_tools"] | None = None,
        request_context: RuntimeContext | None = None,
        selected_tools: list[str] | None = None,
        **kwargs,
    ):
        payload = self._extract_structured_payload(message, instructions=instructions, tool_scope=tool_scope)
        task_message = payload.message
        run_request_context = request_context.copy() if request_context is not None else RuntimeContext()
        run_request_context.system_prompt_override = _default_system_prompt(payload.instructions)

        if payload.tool_scope == "no_tools":
            selected_tools = []

        async for event in super().execute_as_tool(
            message=task_message,
            request_context=run_request_context,
            selected_tools=selected_tools,
            **kwargs,
        ):
            yield event

    def get_display_metadata_for_call(
        self,
        *,
        tool_args: dict[str, Any],
        display_metadata: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        display_name = tool_args.get("display_name")
        display_color = tool_args.get("display_color")
        if display_name is None and display_color is None:
            return display_metadata

        merged = dict(display_metadata or {})
        if display_name is not None:
            merged["display_name"] = display_name
        if display_color is not None:
            merged["icon_color"] = display_color.value if isinstance(display_color, IconColor) else display_color
        return merged

    def _extract_structured_payload(
        self,
        message: str | None,
        *,
        instructions: str | None,
        tool_scope: Literal["parent_tools", "no_tools"] | None,
    ) -> DefaultSubAgentInput:
        if isinstance(message, str):
            try:
                parsed_args = DefaultSubAgentInput.model_validate_json(message)
            except ValidationError as exc:
                if message.lstrip().startswith("{"):
                    try:
                        stripped_message = self._strip_control_fields_from_json(message)
                    except json.JSONDecodeError:
                        raise exc from None
                    parsed = DefaultSubAgentInput.model_validate_json(stripped_message)
                    return DefaultSubAgentInput(
                        instructions=instructions if instructions is not None else parsed.instructions,
                        message=parsed.message,
                        display_name=parsed.display_name,
                        display_color=parsed.display_color,
                        tool_scope=tool_scope if tool_scope is not None else parsed.tool_scope,
                    )
                return DefaultSubAgentInput(
                    instructions=_require_instructions(instructions),
                    message=message,
                    tool_scope=tool_scope if tool_scope is not None else "parent_tools",
                )
            else:
                return DefaultSubAgentInput(
                    instructions=instructions if instructions is not None else parsed_args.instructions,
                    message=parsed_args.message,
                    display_name=parsed_args.display_name,
                    display_color=parsed_args.display_color,
                    tool_scope=tool_scope if tool_scope is not None else parsed_args.tool_scope,
                )

        return DefaultSubAgentInput(
            instructions=_require_instructions(instructions),
            message=_require_message(message),
            tool_scope=tool_scope if tool_scope is not None else "parent_tools",
        )

    def _strip_control_fields_from_json(self, message: str) -> str:
        raw_payload = json.loads(message)
        if not isinstance(raw_payload, dict):
            return message
        payload = {key: value for key, value in raw_payload.items() if key not in self.control_field_names}
        return json.dumps(payload, ensure_ascii=False)
