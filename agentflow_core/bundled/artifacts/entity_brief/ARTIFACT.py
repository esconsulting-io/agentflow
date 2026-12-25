from agentflow_core.artifacts.snapshot import register_snapshot

register_snapshot(
    __file__,
    "Account or opportunity brief",
    "Summarize a supplied account, opportunity, health assessment or churn risk with evidence. Never predict scores.",
)
