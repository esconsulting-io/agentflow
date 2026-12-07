from framework.streaming.response import create_sse_response


def stream(request, events):
    return create_sse_response(request, events)
