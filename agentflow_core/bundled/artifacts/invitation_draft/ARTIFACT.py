from agentflow_core.artifacts.snapshot import register_snapshot

register_snapshot(
    __file__,
    "Meeting invitation",
    "Preview a meeting invitation with recipients, time and agenda. Never sends or books.",
    draft=True,
)
