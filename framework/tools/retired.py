"""Reject reissued calls to retired tools without executing them and keep stored read_file results evictable."""

from framework.exceptions import ToolError

# Stored results of these tools stay evictable from history although the tools are no longer in the catalog.
RETIRED_EVICTABLE_TOOLS = frozenset({"read_file"})
TOOL_RETIRED_ERROR_TYPE = "TOOL_RETIRED"
# Implementations remain callable for already-saved direct executions, not new model calls or assignments.
REPLAY_ONLY_TOOL_NAMES = frozenset({"message_parent", "message_sub_agent", "get_sub_agent_progress", "stop_sub_agent"})

_WEATHER_RETIRED_MESSAGE = (
    "{tool_name} was retired and no weather tool replaces it. Use a web search tool if you have one; "
    "otherwise tell the user live weather is unavailable."
)
_RETIRED_TOOL_MESSAGES = {
    "message_parent": 'Use message_agent(recipient={"type": "parent"}, message=..., mode=...).',
    "message_sub_agent": 'Use message_agent(recipient={"type": "task", "task_id": ...}, message=..., mode=...).',
    "get_sub_agent_progress": "Use get_agent_progress(task_id=...).",
    "stop_sub_agent": "Use stop_agent(task_id=...).",
    "read_file": (
        "read_file was retired. Use read_attachment(file_id, start_line) for chat attachments or "
        "read_kb_document(source, start_line) for knowledge-base documents. "
        'Find generated files with search_attachments(origin="generated").'
    ),
    "get_current_weather": _WEATHER_RETIRED_MESSAGE.format(tool_name="get_current_weather"),
    "get_weather_forecast": _WEATHER_RETIRED_MESSAGE.format(tool_name="get_weather_forecast"),
    "get_user_location": (
        "get_user_location was retired and no tool reads the user's position. Use the Location in <current_user> "
        "if present; otherwise ask the user where they are."
    ),
    "create_artifact_for_review": (
        "create_artifact_for_review was retired. Call create_artifact(artifact_type, content) with the complete "
        "artifact content; a type that requires review opens its review request when saved. Pass the returned "
        "artifact_id to wait_for_artifact_response."
    ),
    "validate_artifact": (
        "validate_artifact was retired. Emit the complete draft_artifact_renderer tag; the server validates it "
        "when saving and returns any errors to fix."
    ),
    "create_html_canvas": (
        "create_html_canvas was retired. Author the canvas inline as a complete <html_canvas> tag in your "
        "response; the server validates it when saving."
    ),
    "create_motion_html_canvas": (
        "create_motion_html_canvas was retired. Author the motion canvas inline as a complete "
        "<motion_html_canvas> tag in your response; the server validates it when saving."
    ),
    "create_podcast_episode": (
        "create_podcast_episode was retired. Write the episode inline as a complete <podcast_episode> tag "
        "with its hosts and script; the server records the audio after it is saved."
    ),
    "update_plan": (
        "update_plan was retired. Read the plan with read_artifact(artifact_id) for its content_hash, then call "
        "update_artifact(artifact_id, expected_content_hash, patch) with a focused JSON patch of its steps."
    ),
    "SlackAgent": (
        "SlackAgent is not a sub-agent of this agent. Do the Slack work directly with your Slack search, read and "
        "send tools; if you have none, tell the user Slack is not connected for this agent."
    ),
    "model_election": (
        "model_election was retired. Use model_council(question, judgment_type=['vote'], options=[...]) for a "
        "tallied vote; add ballot_type='multi_choice' to let each member select several options, and pass "
        "options=['True', 'False'] for a true/false ballot."
    ),
}


def retired_tool_error(tool_name: str) -> ToolError | None:
    message = _RETIRED_TOOL_MESSAGES.get(tool_name)
    if message is None:
        return None
    return ToolError(
        message=message,
        tool_name=tool_name,
        error_type=TOOL_RETIRED_ERROR_TYPE,
        is_retryable=False,
    )
