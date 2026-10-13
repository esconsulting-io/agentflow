"""Attribute evidence tokens within the exact canonical model JSON payload."""

import json

from tiktoken import Encoding

from scripts.eval.kb_annotations import source_segments


def relevant_json_token_ids(payload: str, selected_segments: dict[str, list[int]], encoding: Encoding) -> set[int]:
    """Map validated source selections to actual serialized token positions.

    Keep the original payload as the denominator, including metadata, neighbors
    and repeated evidence. The canonical tool serializer owns this JSON format;
    an unrecognized serialization requires an explicit adapter, not rewriting.
    """
    view = json.loads(payload)
    if json.dumps(view, ensure_ascii=False, sort_keys=True) != payload:
        raise ValueError("Evidence payload must use the exact canonical JSON serialization")
    chunks = [chunk for group in view["results"] for chunk in group["chunks"]]
    citation_ids = [chunk["citation_id"] for chunk in chunks]
    if len(citation_ids) != len(set(citation_ids)):
        raise ValueError("Delivered citation IDs must be unique within a tool output")
    if set(selected_segments) != set(citation_ids):
        raise ValueError("Every delivered passage requires an evidence annotation")
    intervals = []
    cursor = 0
    for chunk in chunks:
        encoded_chunk = json.dumps(chunk, ensure_ascii=False, sort_keys=True)
        start = payload.index(encoded_chunk, cursor)
        cursor = start + len(encoded_chunk)
        content_start = start + encoded_chunk.index('"content": "') + len('"content": "')
        content = chunk["content"]
        segments = {segment.id: segment for segment in source_segments(content)}
        for segment_id in selected_segments[chunk["citation_id"]]:
            segment = segments[segment_id]
            # JSON escapes alter both character positions and the model's token
            # cost. Encode the original prefixes without changing their text.
            lo = content_start + len(json.dumps(content[: segment.start], ensure_ascii=False)[1:-1])
            hi = content_start + len(json.dumps(content[: segment.end], ensure_ascii=False)[1:-1])
            intervals.append((len(payload[:lo].encode()), len(payload[:hi].encode())))
    selected = set()
    offset = 0
    for index, token in enumerate(encoding.encode_ordinary(payload)):
        end = offset + len(encoding.decode_single_token_bytes(token))
        if any(offset < hi and end > lo for lo, hi in intervals):
            selected.add(index)
        offset = end
    if offset != len(payload.encode()):
        raise ValueError("Evidence token offsets must cover the unchanged payload bytes")
    return selected
