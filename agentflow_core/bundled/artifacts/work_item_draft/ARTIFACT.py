from agentflow_core.artifacts.snapshot import register_snapshot

register_snapshot(
    __file__,
    "Task or issue draft",
    "Draft a task or issue. Include any supplied owner, due date and priority in the details.",
    draft=True,
)
