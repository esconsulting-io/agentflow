from __future__ import annotations

import pytest

from framework.attachments import collect_file_ids_from_artifact_content

pytestmark = [pytest.mark.unit]


def test_collects_top_level_audio_file_id() -> None:
    content = {"audio_file_id": "file_abc", "title": "Episode 1"}
    assert collect_file_ids_from_artifact_content(content) == {"file_abc"}


def test_collects_attachments_array_file_ids() -> None:
    content = {
        "to": "x@y.com",
        "attachments": [
            {"file_id": "file_1", "name": "a.pdf"},
            {"file_id": "file_2", "name": "b.pdf"},
        ],
    }
    assert collect_file_ids_from_artifact_content(content) == {"file_1", "file_2"}


def test_collects_nested_image_file_id() -> None:
    content = {"page": {"hero": {"image_file_id": "file_image"}}}
    assert collect_file_ids_from_artifact_content(content) == {"file_image"}


def test_returns_empty_set_for_missing_keys() -> None:
    assert collect_file_ids_from_artifact_content({"title": "no refs"}) == set()


def test_returns_empty_set_for_none() -> None:
    assert collect_file_ids_from_artifact_content(None) == set()


def test_returns_empty_set_for_empty_dict() -> None:
    assert collect_file_ids_from_artifact_content({}) == set()


def test_ignores_non_string_values() -> None:
    content = {
        "audio_file_id": None,
        "attachments": [
            {"file_id": None, "name": "a.pdf"},
            {"file_id": 123, "name": "b.pdf"},
            {"file_id": "", "name": "c.pdf"},
            {"file_id": "file_real", "name": "d.pdf"},
        ],
    }
    assert collect_file_ids_from_artifact_content(content) == {"file_real"}


def test_collects_video_file_id() -> None:
    content = {"video_file_id": "file_video"}
    assert collect_file_ids_from_artifact_content(content) == {"file_video"}


def test_combines_multiple_kinds_of_refs() -> None:
    content = {
        "audio_file_id": "audio",
        "attachments": [{"file_id": "att1"}, {"file_id": "att2"}],
        "thumbnail": {"image_file_id": "img"},
    }
    assert collect_file_ids_from_artifact_content(content) == {"audio", "att1", "att2", "img"}


def test_walks_deeply_nested_lists_and_dicts() -> None:
    content = {
        "sections": [
            {"items": [{"file_id": "a"}, {"file_id": "b"}]},
            {"items": [{"file_id": "c"}]},
        ],
    }
    assert collect_file_ids_from_artifact_content(content) == {"a", "b", "c"}


def test_deduplicates_repeated_file_ids() -> None:
    content = {
        "audio_file_id": "same",
        "attachments": [{"file_id": "same"}, {"file_id": "same"}],
    }
    assert collect_file_ids_from_artifact_content(content) == {"same"}
