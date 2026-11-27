from __future__ import annotations

import pytest

from framework.exceptions import ToolValidationError
from framework.services import sub_agent_messaging_service
from tools.basic import calculator
from tools.internal import background_sub_agents, load_skill, message_parent
from tools.wiki import wiki_tools

pytestmark = [pytest.mark.unit]


def test_calculator_schema_and_approval_are_side_effect_free() -> None:
    """Fails when the provider-facing calculator schema stops stating when number2 is required."""
    tool = calculator.calculator.get()

    assert tool.requires_approval() is False
    assert tool.get_tool_definition()["function"]["parameters"] == {
        "type": "object",
        "properties": {
            "number1": {
                "description": "First operand, or the value whose square root sqrt takes, e.g. 12.5.",
                "type": "number",
            },
            "number2": {
                "type": ["number", "null"],
                "default": None,
                "description": (
                    "Second operand, e.g. 4. "
                    "Required when operator is one of '+', '-', '*', '/', '^'; otherwise omit it or pass null."
                ),
            },
            "operator": {
                "description": (
                    'One of the exact symbols +, -, *, /, ^ (power) or sqrt; words such as "plus" are rejected.'
                ),
                "enum": ["+", "-", "*", "/", "^", "sqrt"],
                "type": "string",
            },
        },
        "required": ["number1", "operator"],
    }


@pytest.mark.asyncio
async def test_calculator_sqrt_does_not_require_dummy_operand() -> None:
    assert await calculator.calculator(9, operator="sqrt") == "Result: 3"


@pytest.mark.parametrize(
    "arguments",
    [
        # Exact arguments GPT-5.4-mini sent on tenant contoso eval runs (2026-09-27).
        {"number1": 0, "number2": None, "operator": "*"},
        {"number1": 1, "operator": "/"},
        {"number1": 9, "number2": 2, "operator": "sqrt"},
    ],
)
def test_calculator_rejects_inapplicable_second_operand_at_the_tool_boundary(arguments: dict[str, object]) -> None:
    """Fails when a binary operation without number2, or sqrt with one, gets past argument validation."""
    with pytest.raises(ToolValidationError) as exc_info:
        calculator.calculator.get().validate_parameters(arguments)

    assert [error["error_type"] for error in exc_info.value.details["validation_errors"]] == ["value_error"]


@pytest.mark.parametrize(
    ("arguments", "error_type"),
    [
        # Exact arguments GPT-5.4-mini sent on tenant contoso eval runs (2026-09-27) before giving up.
        ({"action": "read", "path": "projects/launch.md", "limit": 20, "query": "/", "cursor": "/"}, "value_error"),
        ({"action": "read", "cursor": "next-page"}, "value_error"),
        ({"action": "search"}, "value_error"),
        ({"action": "search", "query": "   "}, "value_error"),
    ],
)
def test_load_wiki_rejects_inapplicable_arguments_at_the_tool_boundary(
    arguments: dict[str, object], error_type: str
) -> None:
    """Fails when search/list-only or missing load_wiki arguments pass validation.

    Mocked eval-environment tools never run the tool body, so this boundary is the only enforcement there.
    """
    with pytest.raises(ToolValidationError) as exc_info:
        wiki_tools.load_wiki.get().validate_parameters(arguments)

    assert [error["error_type"] for error in exc_info.value.details["validation_errors"]] == [error_type]


def test_load_wiki_accepts_null_placeholders_for_inapplicable_arguments() -> None:
    arguments = {"action": "read", "path": "projects/launch.md", "limit": None, "query": None, "cursor": None}

    assert wiki_tools.load_wiki.get().validate_parameters(arguments) == arguments


@pytest.mark.parametrize(
    ("tool", "modes"),
    [
        (message_parent.message_parent, ["send", "send_and_wait"]),
        (background_sub_agents.message_sub_agent, ["send", "send_and_wait"]),
    ],
)
def test_message_tool_schema_states_timeout_applies_only_to_send_and_wait(tool, modes: list[str]) -> None:
    """Fails when the provider-facing message-tool schema stops stating which mode timeout_seconds belongs to."""
    properties = tool.get().get_tool_definition()["function"]["parameters"]["properties"]

    assert properties["mode"]["enum"] == modes
    assert properties["timeout_seconds"] == {
        "exclusiveMinimum": 0,
        "maximum": sub_agent_messaging_service.MESSAGE_WAIT_MAX_SECONDS,
        "type": ["number", "null"],
        "default": None,
        "description": (
            'Seconds mode="send_and_wait" waits for the reply (default 60, max 240). '
            "Only valid when mode is 'send_and_wait'; otherwise omit it or pass null."
        ),
    }


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        (message_parent.message_parent, {"message": "Status?", "timeout_seconds": 30}),
        (background_sub_agents.message_sub_agent, {"task_id": "task_1", "message": "Status?", "timeout_seconds": 30}),
    ],
)
def test_message_tool_rejects_timeout_without_send_and_wait_at_the_tool_boundary(
    tool, arguments: dict[str, object]
) -> None:
    """Fails when timeout_seconds on a non-waiting send gets past argument validation (it was silently ignored)."""
    with pytest.raises(ToolValidationError) as exc_info:
        tool.get().validate_parameters(arguments)

    assert [error["error_type"] for error in exc_info.value.details["validation_errors"]] == ["value_error"]


def test_load_skill_schema_states_when_query_is_required() -> None:
    """Fails when the provider-facing load_skill schema stops stating that query belongs to action='search'."""
    parameters = load_skill.load_skill.get().get_tool_definition()["function"]["parameters"]

    assert parameters["required"] == ["skill_name"]
    assert parameters["properties"]["query"] == {
        "maxLength": load_skill.MAX_SKILL_SEARCH_QUERY_CHARS,
        "minLength": 1,
        "type": ["string", "null"],
        "default": None,
        "description": (
            "Text to find (case-insensitive) in support files. "
            "Required when action is 'search'; otherwise omit it or pass null."
        ),
    }


@pytest.mark.parametrize(
    "arguments",
    [
        {"skill_name": "account-magazine", "action": "search"},
        {"skill_name": "account-magazine", "action": "search", "query": None},
        {"skill_name": "account-magazine", "query": "guide"},
        {"skill_name": "account-magazine", "action": "list", "query": "guide"},
    ],
)
def test_load_skill_query_outside_search_is_rejected_at_the_tool_boundary(arguments: dict[str, object]) -> None:
    """Fails when a search without query, or a query without search, gets past argument validation.

    Mocked eval-environment tools never run the tool body, so this boundary is the only enforcement there.
    """
    with pytest.raises(ToolValidationError) as exc_info:
        load_skill.load_skill.get().validate_parameters(arguments)

    assert [error["error_type"] for error in exc_info.value.details["validation_errors"]] == ["value_error"]
