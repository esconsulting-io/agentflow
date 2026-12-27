from agentflow_core.artifacts.snapshot import register_snapshot

register_snapshot(
    __file__,
    "Task or issue draft",
    "Draft an editable task or issue. Use subject for the task name and details for the description. "
    "Use assignees for comma-separated names, dueDate for a YYYY-MM-DD date, and relatedRecord for a display name. "
    "Use priority high, medium or low when provided. Include all six keys. Use empty strings for unspecified fields. Keep ambiguous dates in details. "
    "Saving edits the draft only. Never claim to have created or assigned a task.",
    draft=True,
)
