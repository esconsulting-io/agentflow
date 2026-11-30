"""Synthetic AWS event-stream frames for HTTP provider contract fixtures."""

import json
import struct
from zlib import crc32


def bedrock_event_frame(event, payload, *, message_type="event"):
    values = {
        ":message-type": message_type,
        ":event-type" if message_type == "event" else ":exception-type": event,
        ":content-type": "application/json",
    }
    headers = b"".join(
        bytes([len(key)]) + key.encode() + b"\x07" + struct.pack("!H", len(value)) + value.encode()
        for key, value in values.items()
    )
    body = json.dumps(payload).encode()
    prelude = struct.pack("!II", len(headers) + len(body) + 16, len(headers))
    message = prelude + struct.pack("!I", crc32(prelude)) + headers + body
    return message + struct.pack("!I", crc32(message))
