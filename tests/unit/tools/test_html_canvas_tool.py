from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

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
            "update_artifact_content",
            new=AsyncMock(return_value=created_artifact),
        ) as update_content,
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
    update_content.assert_awaited_once_with(created_artifact.id, content, "msg_1")
    assert update_state.await_args_list[-1].args[1] == {
        "stream_status": "complete",
        "status_label": None,
        "progress_phase": None,
    }


@pytest.mark.parametrize(
    ("aspect_ratio", "expected"),
    [
        ("1:1", "1:1"),
        ("4:3", "16:9"),
        (None, "16:9"),
    ],
)
def test_motion_canvas_aspect_ratio_is_normalized(aspect_ratio: str | None, expected: str) -> None:
    assert html_canvas_module._normalize_aspect_ratio(aspect_ratio) == expected
