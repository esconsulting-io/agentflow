"""Non-paid contract checks for recorded tool-selection traces, separate from model judging."""

import json
from typing import Any

from jsonschema.validators import validator_for
from referencing import Registry

from agentflow_core.evals.datasets import EvalTurn, QuestionTurn
from agentflow_core.evals.judge_input import tool_requirement_failures


def tool_selection_failures(turn: EvalTurn, trace: dict[str, Any]) -> list[str]:
    """One real call must satisfy each complete predicate; fields never combine across calls."""
    question = QuestionTurn(
        question=turn.user_message,
        expected_answer=turn.reference_response,
        required_tool_calls=turn.required_tool_calls,
        forbidden_tool_calls=turn.forbidden_tool_calls,
    )
    return list(tool_requirement_failures([question], trace).values()) + list(
        tool_argument_failures(turn, trace).values()
    )


def tool_argument_failures(turn: EvalTurn, trace: dict[str, Any]) -> dict[str, str]:
    """Retain one complete-call predicate verdict per tool without executing anything."""
    failures = {}
    for name, schema in turn.required_tool_arguments.items():
        validator = validator_for(schema)(schema, registry=Registry())
        for event in trace["events"]:
            if event["kind"] != "tool_request" or event["tool"] != name:
                continue
            arguments = event.get("arguments")
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments)
                except json.JSONDecodeError:
                    continue
            if isinstance(arguments, dict) and validator.is_valid(arguments):
                break
        else:
            failures[name] = f"No executed {name} call has arguments satisfying the complete dataset predicate."
    return failures
