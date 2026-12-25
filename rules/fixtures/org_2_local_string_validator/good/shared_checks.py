from agentflow_core.utils.validation import is_exact_str, require_exact_str


def require_agent_id(value: object) -> str:
    return require_exact_str(value, "agent_id")


def label_or_error(value: object) -> str:
    if not is_exact_str(value, max_length=64):
        raise TypeError("label must be an exact string of at most 64 characters")
    return value


def summarize(rows: list[str]) -> str:
    names = [row.strip() for row in rows if row != row.strip() or row]
    joined = ", ".join(names)
    prefix = "rows: "
    suffix = "."
    total = len(names)
    return f"{prefix}{joined}{suffix} ({total})"
