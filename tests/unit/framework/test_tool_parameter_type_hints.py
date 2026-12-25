import logging
from typing import Any

from typing_extensions import NotRequired, TypedDict

from agentflow_core.tool_arguments import create_model_from_signature
from agentflow_core.tools.parameter_type_hints import build_parameter_type_hints, format_type_hint


class QuestionOptionPayload(TypedDict):
    id: str
    label: str


class QuestionPayload(TypedDict):
    id: str
    prompt: str
    options: NotRequired[list[QuestionOptionPayload]]
    allow_multiple: NotRequired[bool]
    allow_freeform: NotRequired[bool]


class DataFrame:
    pass


DataFrame.__module__ = "pandas.core.frame"


def test_format_type_hint_uses_compact_python_labels() -> None:
    assert format_type_hint(str) == "str"
    assert format_type_hint(dict[str, Any]) == "dict[str, Any]"
    assert format_type_hint(list[QuestionPayload]) == "QuestionPayload[]"
    assert format_type_hint(DataFrame) == "pd.DataFrame"


def test_build_parameter_type_hints_includes_nested_typed_dict_paths() -> None:
    def ask(questions: list[QuestionPayload], metadata: dict[str, Any]) -> None:
        return None

    param_model = create_model_from_signature(ask, "ask")

    assert build_parameter_type_hints(param_model) == {
        "questions": "QuestionPayload[]",
        "questions.id": "str",
        "questions.prompt": "str",
        "questions.options": "QuestionOptionPayload[]",
        "questions.options.id": "str",
        "questions.options.label": "str",
        "questions.allow_multiple": "bool",
        "questions.allow_freeform": "bool",
        "metadata": "dict[str, Any]",
    }


def test_build_parameter_type_hints_includes_nested_dict_value_paths() -> None:
    def ask(questions_by_id: dict[str, QuestionPayload]) -> None:
        return None

    param_model = create_model_from_signature(ask, "ask")

    hints = build_parameter_type_hints(param_model)

    assert hints["questions_by_id"] == "dict[str, QuestionPayload]"
    assert hints["questions_by_id.id"] == "str"
    assert hints["questions_by_id.prompt"] == "str"
    assert hints["questions_by_id.options"] == "QuestionOptionPayload[]"
    assert hints["questions_by_id.options.id"] == "str"
    assert hints["questions_by_id.options.label"] == "str"


def test_build_parameter_type_hints_warns_for_unresolved_typed_dict_references(caplog) -> None:
    class BrokenPayload(TypedDict):
        child: "MissingPayload"  # noqa: F821 - intentionally unresolved to prove warning behavior.

    def ask(payload: BrokenPayload) -> None:
        return None

    param_model = create_model_from_signature(ask, "ask")

    with caplog.at_level(logging.WARNING, logger="agentflow_core.tools.parameter_type_hints"):
        hints = build_parameter_type_hints(param_model)

    assert hints["payload"] == "BrokenPayload"
    assert hints["payload.child"] == "MissingPayload"
    assert "Failed to resolve type hints for TypedDict" in caplog.text
