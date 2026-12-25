from agentflow_core.artifacts.snapshot import register_snapshot

register_snapshot(
    __file__,
    "Automation outline",
    "Preview an automation trigger and its proposed steps. Does not schedule or run anything.",
    draft=True,
)
