from agentflow_core.artifacts.snapshot import register_snapshot

register_snapshot(
    __file__,
    "Proposed changes",
    "Review proposed single or batch record edits or new custom fields. No changes are applied.",
    draft=True,
)
