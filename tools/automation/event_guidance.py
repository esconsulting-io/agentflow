"""Shared model-facing guidance for workflow event trigger shapes."""

EVENT_TRIGGER_GUIDANCE = (
    "For EVENT triggers, resolve an entry-trigger-supported source and event type with list_automation_events, then "
    'pass them as event_config={"source":"<source>","eventType":"<event_type>"}.'
)
