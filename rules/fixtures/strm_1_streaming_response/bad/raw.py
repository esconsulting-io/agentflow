from fastapi.responses import StreamingResponse


def stream(events):
    return StreamingResponse(events, media_type="text/event-stream")  # expect: STRM-1/streaming-response
