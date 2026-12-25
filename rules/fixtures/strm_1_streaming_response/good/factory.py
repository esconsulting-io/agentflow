from agentflow_core.streaming.response import create_sse_response


def stream(events, lease):
    return create_sse_response(events, cancel_on_disconnect=False, sse_lease=lease)
