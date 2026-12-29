from agentflow_core.artifacts.snapshot import register_snapshot

register_snapshot(
    __file__,
    "Account or opportunity brief",
    "Summarize a supplied account, opportunity, health assessment or churn risk with evidence. Never predict scores. "
    "Put the evidence label in source. Include source_url only when the evidence supplies an absolute HTTP or HTTPS "
    "link. Never invent a link.",
)
