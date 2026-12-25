from agentflow_core.streaming.event_json import create_error_event


def on_failure(exc: Exception) -> dict:
    return create_error_event(exc)
