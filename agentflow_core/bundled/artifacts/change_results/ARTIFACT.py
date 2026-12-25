from agentflow_core.artifacts.snapshot import register_snapshot

register_snapshot(
    __file__, "Change results", "Summarize actual batch outcomes from supplied results, including individual failures."
)
