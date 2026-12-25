from agentflow_core.artifacts.snapshot import register_snapshot

register_snapshot(
    __file__, "Message draft", "Draft an unsent chat message for a channel, thread or person.", draft=True
)
