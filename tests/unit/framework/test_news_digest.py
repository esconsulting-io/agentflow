"""The saved news surface accepts attributed stories without relaxing other timelines."""

from pathlib import Path

import pytest

from agentflow_core.artifacts.custom_renderer import validate_custom_artifact_component_data

VIEW = (Path("agentflow_core/bundled/artifacts/news_digest") / "VIEW.a2mdx").read_text(encoding="utf-8")
STORY = {"id": "story", "title": "Studio opens", "description": "A second location opened today."}


def test_news_sources_round_trip_through_the_bundled_view_only() -> None:
    story = {
        **STORY,
        "source": "Studio",
        "url": "https://studio.example/news",
        "favicon": "https://studio.example/icon.png",
        "thumbnail": "https://studio.example/photo.jpg",
        "thumbnail_alt": "Studio entrance",
    }
    validate_custom_artifact_component_data(VIEW, {"stories": [story, {**STORY, "id": "legacy"}]})
    with pytest.raises(ValueError, match="unsupported fields"):
        validate_custom_artifact_component_data(VIEW.replace('id="news"', 'id="events"'), {"stories": [story]})


@pytest.mark.parametrize("field", ["url", "thumbnail", "favicon"])
def test_untrusted_news_destinations_are_rejected(field: str) -> None:
    with pytest.raises(ValueError, match="HTTPS"):
        validate_custom_artifact_component_data(
            VIEW,
            {"stories": [{**STORY, "source": "Studio", "url": "https://studio.example", field: "javascript:alert(1)"}]},
        )
