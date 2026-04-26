from types import SimpleNamespace

from framework.database.base import AGENT_REASONING_PART_TYPE, AGENT_TEXT_PART_TYPE
from tools.internal.background_sub_agents import _build_status_context


def _part(part_type: str, content: str | None = None, **kwargs):
    return SimpleNamespace(part_type=part_type, content=content, **kwargs)


def test_build_status_context_uses_agent_text_and_skips_reasoning_parts():
    messages = _build_status_context(
        [
            _part("user", "Start the research."),
            _part(AGENT_REASONING_PART_TYPE, "Private scratchpad."),
            _part(AGENT_TEXT_PART_TYPE, "I found the first source."),
            _part(AGENT_TEXT_PART_TYPE, "I am checking the second source."),
        ]
    )

    assert messages == [
        {"role": "user", "content": "Start the research."},
        {"role": "assistant", "content": "I found the first source.\n\nI am checking the second source."},
    ]


def test_build_status_context_folds_tool_activity_after_agent_text():
    messages = _build_status_context(
        [
            _part(AGENT_TEXT_PART_TYPE, "Searching now."),
            _part("tool_request", tool_name="search_web", input_data={"query": "reasoning parts"}),
            _part("tool_response", tool_name="search_web", output_data={"count": 3}),
        ]
    )

    assert messages[0]["role"] == "assistant"
    assert messages[0]["content"].startswith("Searching now.\n\n[Called tool: search_web]")
    assert messages[1] == {"role": "user", "content": "[Tool result: search_web] {'count': 3}"}
