"""Keep stored read_file results evictable and reject reissued calls without executing them."""

from framework.exceptions import ToolError

# read_file shipped with evictable payloads; removing its catalog entry must not pin old results in history.
RETIRED_TOOLS = frozenset({"read_file"})
TOOL_RETIRED_ERROR_TYPE = "TOOL_RETIRED"


def retired_tool_error(tool_name: str) -> ToolError | None:
    if tool_name not in RETIRED_TOOLS:
        return None
    return ToolError(
        message=(
            "read_file was retired. Use read_attachment(file_id, cursor) for chat attachments or "
            "read_kb_document(source, start_line) for knowledge-base documents. "
            'Find generated files with search_attachments(origin="generated").'
        ),
        tool_name=tool_name,
        error_type=TOOL_RETIRED_ERROR_TYPE,
        is_retryable=False,
    )
