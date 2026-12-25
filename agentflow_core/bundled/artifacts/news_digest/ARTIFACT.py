from agentflow_core.artifacts.snapshot import register_snapshot

register_snapshot(
    __file__, "News digest", "Show dated company news with sources. Include the source in each description."
)
