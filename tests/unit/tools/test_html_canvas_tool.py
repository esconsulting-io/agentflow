from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from framework.exceptions import ToolError
from tools.internal import html_canvas as html_canvas_module


@pytest.mark.parametrize(
    ("artifact_type", "expected_progress_phases", "frame_count"),
    [
        ("html_canvas", ["brief", "composition", "visuals"], None),
        ("motion_html_canvas", ["storyboard", "timing", "motion"], 3),
    ],
)
async def test_canvas_artifact_tool_streams_artifact_progress(
    artifact_type: str,
    expected_progress_phases: list[str],
    frame_count: int | None,
) -> None:
    created_artifact = SimpleNamespace(id=f"art_{artifact_type}_1")
    content = {
        "title": "Canvas",
        "html": "<!doctype html><html><body>Canvas</body></html>",
        "source_summary": None,
    }
    if artifact_type == "motion_html_canvas":
        content.update({"duration_seconds": 9, "aspect_ratio": "16:9", "frame_count": frame_count})

    update_state = AsyncMock(return_value=created_artifact)

    async def materialize(**_: object) -> tuple[dict[str, object], int | None]:
        return content, frame_count

    with (
        patch.object(
            html_canvas_module.ArtifactService,
            "create_artifact",
            new=AsyncMock(return_value=created_artifact),
        ) as create_artifact,
        patch.object(html_canvas_module.ArtifactService, "update_artifact_state", new=update_state),
        patch.object(
            html_canvas_module.ArtifactService,
            "merge_artifact_content",
            new=AsyncMock(return_value=created_artifact),
        ) as merge_content,
        patch.object(html_canvas_module, "_materialize_html", new=materialize),
    ):
        streamed = [
            item
            async for item in html_canvas_module._create_canvas_artifact(
                artifact_type=artifact_type,
                brief="Build a compact account visual",
                source_context=None,
                style_hint=None,
                title=None,
                html=None,
                duration_seconds=9 if artifact_type == "motion_html_canvas" else None,
                aspect_ratio="16:9" if artifact_type == "motion_html_canvas" else None,
                kwargs={"conversation_id": "conv_1", "message_id": "msg_1"},
            )
        ]

    progress_events = [item for item in streamed if item.get("type") == "artifact_progress"]
    assert progress_events
    assert progress_events[0]["artifact_id"] == created_artifact.id
    assert progress_events[0]["artifact_type"] == artifact_type
    assert [event["phase"] for event in progress_events[:3]] == expected_progress_phases
    if artifact_type == "html_canvas":
        assert "frame_count" not in progress_events[-1]
    else:
        assert progress_events[-1]["frame_count"] == frame_count
    assert not any(item.get("type") == "tool_progress" for item in streamed)
    assert streamed[-1]["type"] == f"{artifact_type}_result"
    assert streamed[-1]["artifact_id"] == created_artifact.id

    create_state = create_artifact.await_args.kwargs["state"]
    assert create_state["stream_status"] == "in_progress"
    assert create_state["progress_phase"] == expected_progress_phases[0]
    assert create_artifact.await_args.kwargs["validate_content"] is False
    merge_content.assert_awaited_once_with(
        created_artifact.id,
        content,
        "msg_1",
        base_content=create_artifact.await_args.kwargs["content"],
    )
    assert update_state.await_args_list[-1].args[1] == {
        "stream_status": "complete",
        "status_label": None,
        "progress_phase": None,
    }


@pytest.mark.parametrize(
    ("aspect_ratio", "expected"),
    [
        ("1:1", "1:1"),
        (None, "16:9"),
    ],
)
def test_motion_canvas_aspect_ratio_accepts_exact_values_and_default(aspect_ratio: str | None, expected: str) -> None:
    assert (
        html_canvas_module._require_aspect_ratio(
            aspect_ratio,
            tool_name="create_motion_html_canvas",
        )
        == expected
    )


def test_motion_canvas_aspect_ratio_rejects_unknown_value() -> None:
    with pytest.raises(ToolError, match="aspect_ratio must be one of"):
        html_canvas_module._require_aspect_ratio("4:3", tool_name="create_motion_html_canvas")


async def test_canvas_tools_reject_blank_briefs_before_creating_artifact() -> None:
    with (
        patch.object(html_canvas_module.ArtifactService, "create_artifact", new=AsyncMock()) as create_artifact,
        pytest.raises(ToolError, match="brief is required"),
    ):
        _ = [
            item
            async for item in html_canvas_module.create_html_canvas(
                brief="   ",
                conversation_id="conv_1",
                message_id="msg_1",
            )
        ]

    create_artifact.assert_not_awaited()


async def test_canvas_llm_generation_uses_long_tool_request_timeout() -> None:
    captured: dict[str, object] = {}
    response = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(
                    content='{"title":"Canvas","html":"<!doctype html><html><body>Canvas</body></html>"}'
                )
            )
        ]
    )

    class FakeLLMService:
        async def create_chat_completion(self, **kwargs: object) -> object:
            captured.update(kwargs)
            return response

    with patch.object(html_canvas_module.ServiceRegistry, "get", return_value=FakeLLMService()):
        result = await html_canvas_module._llm_json(
            prompt="Create a canvas",
            response_format=html_canvas_module._HTML_CANVAS_SCHEMA,
            kwargs={},
        )

    assert result["title"] == "Canvas"
    assert captured["request_timeout"] == html_canvas_module.LLM_LONG_TOOL_REQUEST_TIMEOUT


async def test_canvas_generator_close_marks_artifact_cancelled() -> None:
    created_artifact = SimpleNamespace(id="art_html_canvas_1")
    update_state = AsyncMock()

    with (
        patch.object(
            html_canvas_module.ArtifactService,
            "create_artifact",
            new=AsyncMock(return_value=created_artifact),
        ),
        patch.object(html_canvas_module.ArtifactService, "update_artifact_state", new=update_state),
    ):
        generator = html_canvas_module._create_canvas_artifact(
            artifact_type="html_canvas",
            brief="Build a compact account visual",
            source_context=None,
            style_hint=None,
            title=None,
            html=None,
            duration_seconds=None,
            aspect_ratio=None,
            kwargs={"conversation_id": "conv_1", "message_id": "msg_1"},
        )
        first = await generator.__anext__()
        assert first["type"] == "artifact_progress"
        await generator.aclose()

    assert update_state.await_args_list[-1].args[1]["stream_status"] == "cancelled"


def test_motion_canvas_schema_bounds_duration() -> None:
    schema = html_canvas_module.create_motion_html_canvas.get().input_schema_openai
    duration_schema = schema["properties"]["duration_seconds"]

    assert duration_schema["minimum"] == 1
    assert duration_schema["maximum"] == 600
