from collections.abc import Collection

KB_RETRIEVAL_TOOL_NAMES = frozenset({"retrieval", "read_kb_document"})


def validate_retrieval_tool_access(kb_ids: Collection[str] | None, tool_names: Collection[str]) -> None:
    if kb_ids and "retrieval" not in tool_names:
        raise ValueError("Selected knowledge bases require the retrieval tool in the agent and run tool selection")
