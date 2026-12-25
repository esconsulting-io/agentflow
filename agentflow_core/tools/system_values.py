"""System values: the values a workspace admin can have the framework fill into a tool argument.

A tool argument bound to a system value (``tools.configuration["bound_arguments"]``, ``{argument: name}``) is
hidden from the agent and filled at execution from the call's :class:`ToolRuntimeContext`, never from model,
approver or caller input. Each value reads only the runtime context, which the framework builds from the
authenticated principal and the run's own coordinates. A value the call does not carry (for example the user's
email on a service-run call) refuses the call; nothing substitutes another value.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, get_args

from agentflow_core.exceptions import ToolValidationError
from agentflow_core.tools.runtime_context import ToolRuntimeContext

SystemValueName = Literal[
    "current_user_id",
    "current_user_email",
    "current_user_display_name",
    "tenant_id",
    "agent_id",
    "conversation_id",
]
SystemValueJsonType = Literal["string"]


@dataclass(frozen=True, slots=True)
class SystemValue:
    """One value the framework can fill into a bound tool argument."""

    name: SystemValueName
    label: str
    description: str
    json_type: SystemValueJsonType
    # The JSON Schema ``format`` every value meets; an argument declaring any other format cannot be bound to it.
    json_format: str | None
    # A representative value an argument's own validation must accept before the argument can be bound.
    example: str
    resolve: Callable[[ToolRuntimeContext], str | None]


SYSTEM_VALUES: tuple[SystemValue, ...] = (
    SystemValue(
        name="current_user_id",
        label="Current user id",
        description=(
            "The person's canonical user id: the same id whichever way they sign in (web, Teams or Slack once "
            "linked to their account). A call with no such person (a service run, an unlinked Slack or Teams "
            "member) cannot fill it."
        ),
        json_type="string",
        json_format=None,
        example="afp:v1:human:YXV0aDA:aHR0cHM6Ly9pZC5leGFtcGxlLmNvbS8:YXV0aDB8MTIzNDU2",
        resolve=lambda runtime: runtime.identity.account_user_id,
    ),
    SystemValue(
        name="current_user_email",
        label="Current user email",
        description=(
            "The email address on the person's sign-in credential (their Slack or Teams profile in those "
            "workspaces). A background run carries none and cannot fill it."
        ),
        json_type="string",
        json_format="email",
        example="person@example.com",
        resolve=lambda runtime: runtime.identity.user_email,
    ),
    SystemValue(
        name="current_user_display_name",
        label="Current user display name",
        description=(
            "The name on the person's sign-in credential (their Slack or Teams profile in those workspaces). A "
            "background run carries none and cannot fill it."
        ),
        json_type="string",
        json_format=None,
        example="Ada Lovelace",
        resolve=lambda runtime: runtime.identity.user_display_name,
    ),
    SystemValue(
        name="tenant_id",
        label="Tenant id",
        description="The workspace the call runs in.",
        json_type="string",
        json_format=None,
        example="acme",
        resolve=lambda runtime: runtime.identity.tenant_id,
    ),
    SystemValue(
        name="agent_id",
        label="Agent id",
        description="The agent that calls the tool.",
        json_type="string",
        json_format=None,
        example="MainAgent",
        resolve=lambda runtime: runtime.identity.agent_id,
    ),
    SystemValue(
        name="conversation_id",
        label="Conversation id",
        description="The conversation the call belongs to.",
        json_type="string",
        json_format=None,
        example="7d0f3c1e-2b4a-4c7e-9a51-3f6b8e2d1c90",
        resolve=lambda runtime: runtime.conversation.conversation_id,
    ),
)
_BY_NAME: dict[str, SystemValue] = {value.name: value for value in SYSTEM_VALUES}
if tuple(_BY_NAME) != get_args(SystemValueName):
    raise RuntimeError("SYSTEM_VALUES must list every SystemValueName exactly once, in declaration order")


def get_system_value(name: object) -> SystemValue:
    """The system value named ``name``.

    Raises:
        ValueError: ``name`` is not a listed system value.
    """
    if not isinstance(name, str) or name not in _BY_NAME:
        raise ValueError(f"Unknown system value {name!r}; system values: {sorted(_BY_NAME)}")
    return _BY_NAME[name]


def resolve_system_value(tool_name: str, argument_name: str, value: SystemValue, runtime: ToolRuntimeContext) -> str:
    """The value ``runtime`` gives ``value`` for one bound argument.

    Raises:
        ToolValidationError: The call carries no such value.
    """
    resolved = value.resolve(runtime)
    if resolved is None:
        raise ToolValidationError(
            message=(
                f"Tool '{tool_name}' cannot run: its argument '{argument_name}' is filled with the "
                f"{value.label.lower()}, which this call does not have."
            ),
            tool_name=tool_name,
            details={"bound_arguments": {argument_name: value.name}},
        )
    return resolved
