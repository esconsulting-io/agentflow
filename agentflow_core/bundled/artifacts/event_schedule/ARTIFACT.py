from agentflow_core.artifacts.snapshot import register_snapshot

register_snapshot(
    __file__,
    "Calendar",
    "Display supplied meetings or events on a calendar. Set date to the first event day in YYYY-MM-DD.",
)
