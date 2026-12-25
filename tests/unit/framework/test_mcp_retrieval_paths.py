"""Model fitter selectors must retrieve the same semantic value from stored MCP output."""

from collections import deque
import json
from types import SimpleNamespace

import pytest

from agentflow_core.first_party.builtins.cached_result import _model_visible_output
from agentflow_core.tool_results.result_bounding import fit_tool_message_to_model, result_page
from agentflow_core.tools.result_serialization import tool_result_to_json_string

UI_MARKER = "UI_METADATA_MUST_NOT_REACH_MODEL"
TEXT = "EXPECTED_SEMANTIC_TEXT:" + "x" * 20_000


@pytest.mark.parametrize("shape", ["long_structured_key", "second_text_block", "embedded_resource", "native_resource"])
def test_actual_fitter_cuts_retrieve_semantic_text_without_ui_metadata(shape):
    """Catch both missing named selectors and ordinal selectors silently addressing the wrong raw field."""
    text = {"type": "text", "text": TEXT, "_meta": {"ui": UI_MARKER}}
    content = [text]
    payload = {"content": content, "isError": False, "_meta": {"ui": UI_MARKER}}
    tool_name = "mcp_docs_read"
    if shape == "long_structured_key":
        payload["structuredContent"] = {"_meta": {"business": "keep business data"}, "long_" * 70: TEXT}
    elif shape == "second_text_block":
        content.insert(0, {"type": "text", "text": "first public block"})
        text["annotations"] = {"priority": 0.5}
    elif shape == "embedded_resource":
        content[0] = {
            "type": "resource",
            "_meta": {"ui": UI_MARKER},
            "resource": {
                "uri": "resource://document",
                "text": TEXT,
                "_meta": {"ui": UI_MARKER},
            },
        }
    value = {"type": "mcp_tool_result", "result": payload, "content_trust": "untrusted_external"}
    if shape == "native_resource":
        tool_name = "read_mcp_resource"
        value = {
            "server": "docs",
            "uri": "resource://document",
            "content_trust": "untrusted_external",
            "contents": [
                {"uri": "resource://document", "text": TEXT, "_meta": {"ui": UI_MARKER}},
                {"uri": "resource://image", "mimeType": "image/png", "blob": "abcd" * 1000, "_meta": {"ui": UI_MARKER}},
            ],
        }
    original = json.dumps(value, sort_keys=True)
    message = {
        "role": "tool",
        "name": tool_name,
        "tool_call_id": "source",
        "content": tool_result_to_json_string(
            value,
            tool_name=tool_name,
            tool_call_id="source",
        ),
    }
    fitted = fit_tool_message_to_model(
        message,
        model="anthropic/claude-sonnet-4-5",
        max_result_tokens=2000,
        count_tokens=lambda item: len(item["content"]),
    )
    assert UI_MARKER not in fitted["content"]
    cuts = json.loads(fitted["content"])["truncations"]
    if shape == "long_structured_key":
        assert any("path_indices" in cut for cut in cuts)
    view = _model_visible_output(
        SimpleNamespace(
            status="completed", part_type="tool_response", tool_name=tool_name, output_data=value, extra_metadata={}
        )
    )
    pending = deque((cut, None, None) for cut in cuts)
    visited = set()
    chunks = {}
    while pending:
        cut, offset, start = pending.popleft()
        selector = {"path": cut["path"]} if "path" in cut else {"path_indices": cut["path_indices"]}
        key = (json.dumps(selector, sort_keys=True), offset, start)
        if key in visited:
            continue
        visited.add(key)
        page = result_page(
            view,
            cache_id="source",
            path=selector.get("path", ""),
            path_indices=selector.get("path_indices"),
            budget_chars=10_000,
            offset=offset,
            limit=None,
            start_char=start,
        )
        assert UI_MARKER not in json.dumps(page)
        if page["kind"] == "text" and page["total_chars"] == len(TEXT):
            assert page["text"] == TEXT[page["start_char"] : page["start_char"] + len(page["text"])]
            chunks[page["start_char"]] = page["text"]
            if page["next_start_char"] is not None:
                pending.append((cut, None, page["next_start_char"]))
        pending.extend((child, None, None) for child in page.get("truncations", []))
        if page.get("next_offset") is not None:
            pending.append((cut, page["next_offset"], None))
    assert "".join(chunks[start] for start in sorted(chunks)) == TEXT
    assert json.dumps(value, sort_keys=True) == original
