"""Shared model-facing guidance for workflow event trigger shapes."""

EVENT_TRIGGER_GUIDANCE = (
    "For EVENT triggers, event_config must use workflow event names exactly, for example "
    '{"source":"slack","eventType":"message_posted"} for Slack messages, '
    '{"source":"slack","eventType":"agent_mentioned"} for Slack app mentions, or '
    '{"source":"mail","eventType":"email_received"} for received email.'
)
