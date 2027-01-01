"""Model-only projection of full, durably stored MCP results."""

from typing import Any


def _clear_ui_containers(value: dict[str, Any]) -> None:
    for key, empty in (("annotations", {}), ("icons", [])):
        if key in value:
            value[key] = empty


def _binary_stub(content: dict[str, Any], *, key: str, path: str) -> None:
    content[key] = (
        f"[{content.get('mimeType', 'unknown MIME type')} binary: {len(content[key])} base64 characters; "
        f"retrieve full bytes with get_cached_result at {path}]"
    )


def model_facing_resource_result(value: dict[str, Any]) -> dict[str, Any]:
    """Keep canonical retrieval keys and replace binary values only in the model view."""
    view = mcp_retrieval_view(value)
    for index, content in enumerate(view["contents"]):
        if "blob" in content:
            _binary_stub(content, key="blob", path=f"contents[{index}].blob")
    return view


def model_facing_mcp_result(value: dict[str, Any]) -> dict[str, Any]:
    """Keep canonical key/list topology so every fitter selector addresses the stored result."""
    view = mcp_retrieval_view(value)
    payload = view["result"]
    structured = payload.get("structuredContent") is not None
    for index, block in enumerate(payload.get("content", [])):
        kind = block["type"]
        if kind == "text" and structured:
            block["text"] = "[See structuredContent.]"
        elif kind in ("image", "audio"):
            _binary_stub(block, key="data", path=f"result.content[{index}].data")
        elif kind == "resource":
            resource = block["resource"]
            if "text" in resource and structured:
                resource["text"] = "[See structuredContent.]"
            if "blob" in resource:
                _binary_stub(resource, key="blob", path=f"result.content[{index}].resource.blob")
    return view


def mcp_result_images(value: Any, *, tool_call_id: str, tool_name: str | None = None) -> list[dict[str, Any]]:
    """Carry pixels as transient message metadata, never in model-visible JSON text."""
    if tool_name == "preview_presentation" and isinstance(value, dict):
        return [
            {"tool_call_id": tool_call_id, "data": data, "mimeType": "image/png", "retrieval_path": f"images[{i}]"}
            for i, data in enumerate(value.get("images", []))
        ]
    if tool_name == "read_mcp_resource" and isinstance(value, dict) and "contents" in value:
        return [
            {
                "tool_call_id": tool_call_id,
                "data": content["blob"],
                "mimeType": content["mimeType"],
                "retrieval_path": f"contents[{index}].blob",
            }
            for index, content in enumerate(value["contents"])
            if "blob" in content
            and isinstance(content.get("mimeType"), str)
            and content["mimeType"].startswith("image/")
        ]
    if not isinstance(value, dict) or value.get("type") != "mcp_tool_result":
        return []
    payload = value["result"]
    images = []
    for index, block in enumerate(payload.get("content", [])):
        if block["type"] == "image":
            images.append(
                {
                    "tool_call_id": tool_call_id,
                    "data": block["data"],
                    "mimeType": block["mimeType"],
                    "retrieval_path": f"result.content[{index}].data",
                }
            )
        elif block["type"] == "resource":
            resource = block["resource"]
            mime_type = resource.get("mimeType")
            if "blob" in resource and isinstance(mime_type, str) and mime_type.startswith("image/"):
                images.append(
                    {
                        "tool_call_id": tool_call_id,
                        "data": resource["blob"],
                        "mimeType": resource["mimeType"],
                        "retrieval_path": f"result.content[{index}].resource.blob",
                    }
                )
    return images


def mcp_retrieval_view(value: dict[str, Any]) -> dict[str, Any]:
    """Keep natural byte paths while excluding protocol-owned UI metadata from model retrieval.

    structuredContent is application data: its business fields named `_meta` remain retrievable.
    """

    def without_meta(content: dict[str, Any]) -> dict[str, Any]:
        visible = {key: item for key, item in content.items() if key != "_meta"}
        _clear_ui_containers(visible)
        return visible

    if value.get("type") != "mcp_tool_result":
        return {**value, "contents": [without_meta(content) for content in value["contents"]]}
    payload = without_meta(value["result"])
    if "content" in payload:
        blocks = []
        for content in payload["content"]:
            block = without_meta(content)
            if block["type"] == "resource":
                block["resource"] = without_meta(block["resource"])
            blocks.append(block)
        payload["content"] = blocks
    return {**value, "result": payload}
