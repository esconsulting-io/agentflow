"""Tests for persisted artifact content contracts."""

import pytest

from framework.artifacts.defaults import load_artifact_defaults
from framework.artifacts.specs import (
    ArtifactContentValidationError,
    get_content_schema,
    normalize_artifact_content,
)
from framework.artifacts.task_payloads import normalize_tasks_table_payload

load_artifact_defaults()


class TestCommunicationAndTaskTableContentSchemas:
    @pytest.mark.parametrize("missing_field", ["to", "subject", "body"])
    def test_draft_email_requires_renderer_fields(self, missing_field: str):
        content = {
            "to": "alice@example.com",
            "subject": "Quarterly update",
            "body": "Here is the latest update.",
        }
        content.pop(missing_field)

        assert get_content_schema("draft_email") is not None
        with pytest.raises(ArtifactContentValidationError):
            normalize_artifact_content("draft_email", content)

    def test_draft_email_accepts_agent_and_editor_shapes(self):
        agent_content = {
            "to": "alice@example.com, bob@example.com",
            "cc": "carol@example.com",
            "subject": "Quarterly update",
            "body": "Here is the latest update.",
            "attachments": [
                {
                    "file_id": "file-report",
                    "name": "Quarterly-report.pdf",
                    "size": 2048,
                    "type": "",
                    "content_type": "application/pdf",
                }
            ],
            "reply_to_email_id": "email-1",
            "thread_id": "thread-1",
        }
        editor_content = {
            "to": ["alice@example.com", "bob@example.com"],
            "cc": [],
            "bcc": [],
            "subject": "Quarterly update",
            "body": "<p>Here is the edited update.</p>",
            "attachments": [
                {
                    "file_id": "file-report",
                    "name": "Quarterly-report.pdf",
                    "size": 2048,
                    "type": "application/pdf",
                }
            ],
        }

        assert normalize_artifact_content("draft_email", agent_content)["to"] == agent_content["to"]
        assert normalize_artifact_content("draft_email", editor_content)["to"] == editor_content["to"]

        with pytest.raises(ArtifactContentValidationError):
            normalize_artifact_content("draft_email", {**agent_content, "unsupported": True})

    def test_draft_email_accepts_unresolved_structured_attachment(self):
        content = {
            "to": "alice@example.com",
            "subject": "Quarterly update",
            "body": "Here is the latest update.",
            "attachments": [{"file_id": None, "name": "missing.pdf"}],
        }

        normalized = normalize_artifact_content("draft_email", content)

        assert normalized["attachments"] == [
            {
                "file_id": None,
                "name": "missing.pdf",
                "size": None,
                "type": None,
                "content_type": None,
            }
        ]

        with pytest.raises(ArtifactContentValidationError):
            normalize_artifact_content(
                "draft_email",
                {**content, "attachments": [{"file_id": "", "name": "missing.pdf"}]},
            )

    @pytest.mark.parametrize(
        ("artifact_type", "content"),
        [
            (
                "draft_email",
                {"to": "alice@example.com", "subject": "Quarterly update", "body": "Latest update."},
            ),
            ("draft_slack_message", {"channel": "C123", "text": "Latest update."}),
        ],
    )
    def test_communication_drafts_canonicalize_legacy_materialized_attachments(
        self,
        artifact_type: str,
        content: dict,
    ):
        content["attachments"] = [
            {
                "art_id": "art_report",
                "format": "pdf",
                "file_id": "file-report",
                "name": "report.pdf",
            }
        ]

        normalized = normalize_artifact_content(artifact_type, content)

        assert normalized["attachments"][0]["file_id"] == "file-report"
        assert "art_id" not in normalized["attachments"][0]
        assert "format" not in normalized["attachments"][0]

    @pytest.mark.parametrize("missing_field", ["channel", "text"])
    def test_draft_slack_message_requires_renderer_fields(self, missing_field: str):
        content = {"channel": "C123", "text": "Status update"}
        content.pop(missing_field)

        assert get_content_schema("draft_slack_message") is not None
        with pytest.raises(ArtifactContentValidationError):
            normalize_artifact_content("draft_slack_message", content)

    def test_draft_slack_message_preserves_structured_strings_and_enriched_attachments(self):
        content = {
            "channel": "C123",
            "text": "Status update",
            "thread_ts": "1772209677.883789",
            "scheduled_at": "2026-08-10T14:30:00Z",
            "attachments": [
                {
                    "file_id": "file-report",
                    "name": "Quarterly-report.pdf",
                    "size": 2048,
                    "type": "",
                    "content_type": "application/pdf",
                }
            ],
        }

        normalized = normalize_artifact_content("draft_slack_message", content)

        assert normalized["thread_ts"] == "1772209677.883789"
        assert normalized["scheduled_at"] == "2026-08-10T14:30:00Z"
        assert normalized["attachments"][0]["content_type"] == "application/pdf"

        with pytest.raises(ArtifactContentValidationError):
            normalize_artifact_content("draft_slack_message", {**content, "send_now": True})

    def test_tasks_table_accepts_only_the_canonical_persisted_shape(self):
        cached_payload = {
            "task_uuids": [" task-1 ", "", "task-2"],
            "title": " Saved tasks ",
            "pagination": {"page": 1},
        }

        canonical = normalize_tasks_table_payload(cached_payload)

        assert canonical == {"taskUuids": ["task-1", "task-2"], "title": "Saved tasks"}
        assert normalize_artifact_content("tasks_table", canonical) == canonical
        assert get_content_schema("tasks_table") is not None

        with pytest.raises(ArtifactContentValidationError):
            normalize_artifact_content("tasks_table", {"task_uuids": ["task-1"]})

        with pytest.raises(ArtifactContentValidationError):
            normalize_artifact_content(
                "tasks_table",
                {"taskUuids": ["task-1"], "title": "Tasks", "unsupported": True},
            )

    @pytest.mark.parametrize(
        "cached_payload",
        [
            {"tasks": {"data": []}},
            {"data": [], "title": " "},
        ],
    )
    def test_tasks_table_normalizes_empty_task_list_payloads(self, cached_payload: dict):
        canonical = normalize_tasks_table_payload(cached_payload)

        assert canonical == {
            "taskUuids": [],
            "title": cached_payload.get("title", "Tasks").strip() or "Tasks",
        }
        assert normalize_artifact_content("tasks_table", canonical) == canonical
