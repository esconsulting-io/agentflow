"""Walk artifact content payloads to find referenced attachment file_ids."""

from __future__ import annotations

from typing import Any

_FILE_ID_KEYS: frozenset[str] = frozenset(
    {
        "file_id",
        "audio_file_id",
        "image_file_id",
        "video_file_id",
    }
)


def collect_file_ids_from_artifact_content(content: dict[str, Any] | None) -> set[str]:
    """Recursively walk artifact content and collect every value at a known file_id key.

    Handles top-level scalars (e.g. ``content["audio_file_id"]``) and nested
    arrays of dicts (e.g. ``content["attachments"][i]["file_id"]``). Covers
    ``podcast_episode.audio_file_id``, ``draft_email.attachments[].file_id``,
    ``draft_slack_message.attachments[].file_id``,
    ``draft_meeting_invite.attachments[].file_id``, and any future artifact
    that references attachments by file_id.
    """
    found: set[str] = set()
    if not content:
        return found

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key in _FILE_ID_KEYS and isinstance(value, str) and value:
                    found.add(value)
                else:
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(content)
    return found
