from agentflow_core.artifacts.snapshot import register_snapshot

register_snapshot(
    __file__, "Vote summary", "Present supplied model election votes and rationales. Never simulate a model run."
)
