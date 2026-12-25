"""MCP image evidence is pixels only at dispatch and shares the file-view budget."""

import base64
import io
import json

from PIL import Image

from agentflow_core.file_views import MAX_TURN_IMAGES, ViewedFile, append_view_images
from agentflow_core.mcp_result_view import mcp_result_images
from agentflow_core.model_requests.message_metadata import TOOL_IMAGE_BLOCKS_KEY
from agentflow_core.tools.result_serialization import tool_result_to_json_string


def _result(count=1):
    image = io.BytesIO()
    Image.new("RGB", (2, 2), color="red").save(image, format="PNG")
    data = base64.b64encode(image.getvalue()).decode()
    return {
        "type": "mcp_tool_result",
        "result": {
            "content": [{"type": "image", "mimeType": "image/png", "data": data} for _ in range(count)],
            "structuredContent": {"answer": 42},
        },
        "content_trust": "untrusted_external",
    }


def _message(result):
    return {
        "role": "tool",
        "name": "mcp_chart",
        "tool_call_id": "chart_call",
        "content": tool_result_to_json_string(result, tool_name="mcp_chart", tool_call_id="chart_call"),
        TOOL_IMAGE_BLOCKS_KEY: mcp_result_images(result, tool_call_id="chart_call"),
    }


async def test_native_pixels_are_dispatch_only_and_text_models_keep_explicit_stubs():
    result = _result()
    message = _message(result)
    data = result["result"]["content"][0]["data"]
    assert data not in message["content"]
    projected = json.loads(message["content"])
    assert projected["type"] == "mcp_tool_result"
    assert projected["result"]["structuredContent"] == {"answer": 42}
    assert set(projected["result"]["content"][0]) == set(result["result"]["content"][0])
    assert "result.content[0].data" in projected["result"]["content"][0]["data"]
    vision = await append_view_images([message], model="openai/gpt-5.4-mini", conversation_id=None)
    parts = vision[-1]["content"]
    images = [part for part in parts if part["type"] == "image_url"]
    assert len(images) == 1 and images[0]["image_url"]["url"].startswith("data:image/")
    assert "chart_call" in str(parts) and "untrusted external" in str(parts)
    assert all(TOOL_IMAGE_BLOCKS_KEY not in item for item in vision)
    assert result["result"]["content"][0]["data"] == data
    text = await append_view_images([message], model="openai/gpt-3.5-turbo", conversation_id=None)
    assert "does not support vision" in text[-1]["content"]
    assert all(TOOL_IMAGE_BLOCKS_KEY not in item for item in text)
    assert data not in str(text)


async def test_native_mcp_and_explicit_file_view_share_sixteen_image_budget(monkeypatch):
    result = _result(MAX_TURN_IMAGES + 1)
    data = result["result"]["content"][0]["data"]
    source = "attachment://visible-image"
    sha = "a" * 64
    view_request = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "view_call",
                "type": "function",
                "function": {"name": "view_file", "arguments": json.dumps({"source": source})},
            }
        ],
    }
    view_response = {
        "role": "tool",
        "name": "view_file",
        "tool_call_id": "view_call",
        "content": json.dumps({"status": "view_prepared", "source": source, "kind": "image", "asset_sha256": sha}),
    }

    async def load_image(selection):
        assert selection.source == source
        return ViewedFile(kind="image", checksum=sha, page_count=1, image_url=f"data:image/png;base64,{data}")

    monkeypatch.setattr("agentflow_core.file_views.require_selected_view", load_image)
    messages = [view_request, view_response, _message(result)]
    projected = await append_view_images(messages, model="openai/gpt-5.4-mini", conversation_id=None)
    parts = projected[-1]["content"]
    assert len([part for part in parts if part["type"] == "image_url"]) == MAX_TURN_IMAGES
    assert "2 MCP images were not supplied" in str(parts)
    assert TOOL_IMAGE_BLOCKS_KEY in messages[-1]  # Projection never mutates durable history.


async def test_invalid_remote_image_stays_retrievable_without_breaking_model_dispatch():
    result = _result()
    result["result"]["content"][0]["data"] = "bm90LWFuLWltYWdl"
    projected = await append_view_images([_message(result)], model="openai/gpt-5.4-mini", conversation_id=None)
    parts = projected[-1]["content"]
    assert not [part for part in parts if part["type"] == "image_url"]
    assert "could not be decoded safely" in str(parts)
    assert result["result"]["content"][0]["data"] == "bm90LWFuLWltYWdl"
