"""Tests for artifact type specs: summarizers."""

from unittest.mock import AsyncMock

import pytest

from framework.artifacts.defaults import (
    ArtifactBackendActionRoute,
    ProgressPhrase,
    get_artifact_default,
    load_artifact_defaults,
)
from framework.artifacts.progress import (
    MIN_TRUNCATED_ARTIFACT_TEXT_LIMIT,
    ArtifactProgressContractError,
    advance_artifact_progress,
    artifact_progress_payload,
    artifact_progress_payload_from_updates,
    artifact_progress_state,
    artifact_progress_state_from_updates,
    artifact_result_delta_payload,
    require_artifact_progress_payload,
    require_artifact_progress_state,
    truncate_artifact_text,
)
from framework.artifacts.specs import (
    ArtifactContentValidationError,
    artifact,
    get_content_schema,
    normalize_artifact_content,
)
from framework.artifacts.summarizers import get_summarizer

# Trigger filesystem discovery so each ``artifacts/<type>/ARTIFACT.py`` fires
# its ``@artifact`` decorator and registers its summarizer in _SUMMARIZERS.
# In production this runs during tenant_bootstrap; tests don't hit that path.
load_artifact_defaults()

_summarize_draft_email = get_summarizer("draft_email")
_summarize_draft_meeting_invite = get_summarizer("draft_meeting_invite")
_summarize_draft_slack_message = get_summarizer("draft_slack_message")
_summarize_draft_task = get_summarizer("draft_task")
_summarize_automation = get_summarizer("automation")
_summarize_draft_plan = get_summarizer("draft_plan")
_summarize_report = get_summarizer("report")
_summarize_calendar = get_summarizer("calendar")
_summarize_magazine = get_summarizer("magazine")
_summarize_html_canvas = get_summarizer("html_canvas")
_summarize_motion_html_canvas = get_summarizer("motion_html_canvas")
_summarize_podcast_episode = get_summarizer("podcast_episode")
_summarize_model_council = get_summarizer("model_council")
_summarize_model_election = get_summarizer("model_election")


def test_inline_artifacts_do_not_auto_open_sidebar():
    from framework.artifacts.defaults import _DEFAULTS

    assert _DEFAULTS["calendar"].display_mode == "inline"
    assert _DEFAULTS["calendar"].auto_open == "never"
    assert _DEFAULTS["magazine"].display_mode == "inline"
    assert _DEFAULTS["magazine"].auto_open == "never"
    assert _DEFAULTS["podcast_episode"].display_mode == "inline"
    assert _DEFAULTS["podcast_episode"].auto_open == "never"


def test_artifact_decorator_rejects_retired_canvas_display_mode():
    with pytest.raises(ValueError, match="display_mode must be one of"):

        @artifact(
            artifact_type="retired_canvas_artifact",
            label="Retired canvas artifact",
            description="Used to verify that canvas is no longer an accepted display mode.",
            display_mode="canvas",
        )
        def _summarize(_content: dict) -> dict:
            return {}


def test_artifact_decorator_requires_exact_backend_route_ownership():
    with pytest.raises(ValueError, match="must exactly match backend_actions"):

        @artifact(
            artifact_type="missing_backend_route",
            label="Missing backend route",
            description="Invalid backend route ownership contract.",
            backend_actions=("apply",),
        )
        def _summarize(_content: dict) -> dict:
            return {}


def test_artifact_decorator_rejects_invalid_policy_metadata():
    with pytest.raises(ValueError, match="server_managed_content_keys"):

        @artifact(
            artifact_type="invalid_managed_key",
            label="Invalid managed key",
            description="Invalid managed content policy contract.",
            server_managed_content_keys=("bad key",),
        )
        def _summarize(_content: dict) -> dict:
            return {}

    with pytest.raises(ValueError, match="default_export_format"):

        @artifact(
            artifact_type="invalid_export_default",
            label="Invalid export default",
            description="Invalid export format policy contract.",
            export_formats=("csv",),
            default_export_format="xlsx",
        )
        def _summarize(_content: dict) -> dict:
            return {}


def test_artifact_decorator_requires_synchronous_cache_ref_normalizer():
    with pytest.raises(TypeError, match="cache_ref_normalizer must be callable"):

        @artifact(
            artifact_type="invalid_cache_ref_normalizer",
            label="Invalid cache ref normalizer",
            description="Invalid cache result transform contract.",
            cache_ref_normalizer="not-callable",  # type: ignore[arg-type]
        )
        def _summarize_not_callable(_content: dict) -> dict:
            return {}

    async def _async_normalizer(_content: dict) -> dict:
        return {}

    with pytest.raises(TypeError, match="cache_ref_normalizer must be synchronous"):

        @artifact(
            artifact_type="async_cache_ref_normalizer",
            label="Async cache ref normalizer",
            description="Invalid asynchronous cache result transform contract.",
            cache_ref_normalizer=_async_normalizer,
        )
        def _summarize_async(_content: dict) -> dict:
            return {}


def test_artifact_owned_policy_preserves_current_runtime_contracts():
    defaults = _by_name()

    automation = defaults["automation"]
    assert automation.llm_authored is False
    assert automation.backend_action_routes["delete"] == ArtifactBackendActionRoute(
        method="DELETE", path="/artifacts/{artifact_id}/automation"
    )
    assert "journeyUuid" in automation.server_managed_content_keys
    assert "sync_status" in automation.server_managed_state_keys

    warehouse = defaults["warehouse_query_result"]
    assert warehouse.export_formats == frozenset({"csv", "xlsx"})
    assert warehouse.default_export_format == "xlsx"


def test_model_council_is_tool_driven_not_xml_streamed():
    default = get_artifact_default("model_council")

    assert default is not None
    assert default.supports_streaming is False
    assert default.auto_open == "on_complete"


def test_model_election_is_tool_driven_not_xml_streamed():
    default = get_artifact_default("model_election")

    assert default is not None
    assert default.supports_streaming is False
    assert default.auto_open == "on_complete"


def test_draft_plan_is_tool_driven_not_global_xml_streamed():
    default = get_artifact_default("draft_plan")

    assert default is not None
    assert default.supports_streaming is False
    assert default.auto_open == "on_complete"


def test_model_council_summary_reports_real_round_count_only():
    preview = _summarize_model_council(
        {
            "question": "Should we migrate?",
            "rounds": 4,
            "max_turns": 9,
            "orchestration_mode": "directed",
            "deliberation_style": "skeptical",
            "judgment_type": ["majority_opinion", "dissenting_opinion"],
            "phase": "round_3",
            "cast": [{"name": "Hypatia"}],
            "turns": [{"round": 1}],
        }
    )

    assert preview["rounds"] == 4
    assert preview["max_turns"] == 9
    assert preview["orchestration_mode"] == "directed"
    assert preview["deliberation_style"] == "skeptical"
    assert preview["judgment_type"] == ["majority_opinion", "dissenting_opinion"]
    assert preview["council_names"] == ["Hypatia"]

    malformed_preview = _summarize_model_council({"question": "Should we migrate?", "rounds": True})
    assert malformed_preview["rounds"] is None


def test_model_election_summary_reports_tally_and_votes():
    preview = _summarize_model_election(
        {
            "question": "Which path wins?",
            "ballot_type": "single_choice",
            "options": ["Ship", "Wait"],
            "phase": "complete",
            "cast": [{"name": "Socrates"}],
            "turns": [{"round": 1}],
            "votes": [{"speaker": "Socrates", "vote": "Ship", "status": "cast"}],
            "tally": {
                "total_ballots": 1,
                "cast_ballots": 1,
                "abstentions": 0,
                "options": [{"option": "Ship", "votes": 1}, {"option": "Wait", "votes": 0}],
                "winners": ["Ship"],
                "tie": False,
            },
        }
    )

    assert preview["title"] == "Which path wins?"
    assert preview["subtitle"] == "Winner: Ship"
    assert preview["ballot_type"] == "single_choice"
    assert preview["options"] == ["Ship", "Wait"]
    assert preview["council_names"] == ["Socrates"]
    assert preview["turn_count"] == 1
    assert preview["vote_count"] == 1


def test_artifact_result_delta_payload_omits_empty_optional_fields():
    payload = artifact_result_delta_payload(
        artifact_id="art_live_1",
        artifact_type="tenant_custom_artifact",
        conversation_id="conv_live",
        content={"title": "Partial"},
        state={"stream_status": "executing"},
    )

    assert payload == {
        "type": "artifact_result_delta",
        "artifact_id": "art_live_1",
        "artifact_type": "tenant_custom_artifact",
        "conversation_id": "conv_live",
        "content": {"title": "Partial"},
        "state": {"stream_status": "executing"},
    }


def test_artifact_result_delta_payload_logs_preview_validation_errors(monkeypatch):
    import framework.artifacts.preview as preview_module
    import framework.artifacts.progress as progress_module

    warnings = []

    def _raise_preview_error(_artifact_type, _content):
        raise ValueError("missing preview title")

    def _capture_warning(message, *, event=None, data=None):
        warnings.append({"message": message, "event": event, "data": data})

    monkeypatch.setattr(preview_module, "compute_artifact_preview", _raise_preview_error)
    monkeypatch.setattr(progress_module.logger, "warning", _capture_warning)

    payload = artifact_result_delta_payload(
        artifact_id="art_live_1",
        artifact_type="report",
        conversation_id="conv_live",
        content={"title": "Partial"},
    )

    assert payload == {
        "type": "artifact_result_delta",
        "artifact_id": "art_live_1",
        "artifact_type": "report",
        "conversation_id": "conv_live",
        "content": {"title": "Partial"},
    }
    assert warnings == [
        {
            "message": "Failed to compute artifact live preview",
            "event": "artifact.result_delta_preview_failed",
            "data": {
                "artifact_id": "art_live_1",
                "artifact_type": "report",
                "error": "missing preview title",
            },
        }
    ]


# ---------------------------------------------------------------------------
# _summarize_draft_email
# ---------------------------------------------------------------------------


class TestSummarizeDraftEmail:
    def test_full_content(self):
        body = "Please find attached the Q2 report." * 20
        content = {
            "to": "alice@example.com",
            "cc": "bob@example.com",
            "bcc": "eve@example.com",
            "subject": "Q2 Report",
            "body": body,
        }
        result = _summarize_draft_email(content)
        assert result["to"] == "alice@example.com"
        assert result["cc"] == "bob@example.com"
        assert result["bcc"] == "eve@example.com"
        assert result["subject"] == "Q2 Report"
        # Full body flows through verbatim so the agent can ground
        # revise-in-place turns against its own prior output.
        assert result["body_preview"] == body

    def test_minimal_content(self):
        result = _summarize_draft_email({"to": "a@b.com", "subject": "Hi"})
        assert result["to"] == "a@b.com"
        assert result["subject"] == "Hi"
        assert result["cc"] is None
        assert result["bcc"] is None
        assert result["body_preview"] == ""

    def test_empty_content(self):
        result = _summarize_draft_email({})
        assert result["title"] == "Untitled email"
        assert result["to"] == "?"
        assert result["subject"] == "Untitled email"
        assert result["cc"] is None
        assert result["bcc"] is None
        assert result["body_preview"] == ""

    def test_pathological_body_capped(self):
        # Discovery imports ARTIFACT.py under a synthetic module name; reuse
        # that import so the @artifact decorator doesn't fire twice and raise
        # a duplicate-registration error.
        import sys

        artifact_module = sys.modules["framework.artifacts._discovered.draft_email"]
        cap = artifact_module._MAX_BODY_PREVIEW_CHARS

        body = "A" * (cap + 5_000)
        result = _summarize_draft_email({"to": "a@b.com", "subject": "Big", "body": body})
        # Pathological bodies (e.g. streamed-bug overflow, huge quoted reply
        # chain) get truncated to the cap so they don't replay verbatim into
        # every subsequent turn.
        assert len(result["body_preview"]) == cap
        assert result["body_preview"] == body[:cap]


# ---------------------------------------------------------------------------
# _summarize_draft_meeting_invite
# ---------------------------------------------------------------------------


class TestSummarizeDraftMeetingInvite:
    def test_full_content(self):
        content = {
            "name": "Sprint Planning",
            "startDateTime": "2026-04-10T09:00:00Z",
            "endDateTime": "2026-04-10T10:00:00Z",
            "attendeeEmails": ["alice@example.com", "bob@example.com"],
            "description": "Weekly sprint planning session" * 20,
        }
        result = _summarize_draft_meeting_invite(content)
        assert result["name"] == "Sprint Planning"
        assert result["start"] == "2026-04-10T09:00:00Z"
        assert result["end"] == "2026-04-10T10:00:00Z"
        assert result["attendeeEmails"] == ["alice@example.com", "bob@example.com"]
        assert len(result["description_preview"]) <= 200

    def test_minimal_content(self):
        result = _summarize_draft_meeting_invite({"name": "Standup", "startDateTime": "2026-04-10T09:00:00Z"})
        assert result["name"] == "Standup"
        assert result["start"] == "2026-04-10T09:00:00Z"
        assert result["end"] is None
        assert result["attendeeEmails"] is None
        assert result["description_preview"] is None

    def test_empty_content(self):
        result = _summarize_draft_meeting_invite({})
        assert result["title"] == "Untitled meeting"
        assert result["name"] == "Untitled meeting"
        assert result["start"] == "?"
        assert result["end"] is None
        assert result["description_preview"] is None

    def test_saved_attachment_shape_matches_reviewed_action_shape(self):
        from artifacts.draft_meeting_invite.schema import (
            DraftMeetingInviteContent,
            ReviewedMeetingInviteContent,
        )

        content = {
            "name": "Sprint Planning",
            "startDateTime": "2026-04-10T09:00:00Z",
            "endDateTime": "2026-04-10T10:00:00Z",
            "timezone": None,
            "attendeeEmails": ["alice@example.com"],
            "description": None,
            "attachments": [{"file_id": "file-1"}],
        }

        assert DraftMeetingInviteContent.model_validate(content).model_dump(mode="json") == (
            ReviewedMeetingInviteContent.model_validate(content).model_dump(mode="json")
        )


# ---------------------------------------------------------------------------
# _summarize_draft_slack_message
# ---------------------------------------------------------------------------


class TestSummarizeDraftSlackMessage:
    def test_full_content(self):
        content = {
            "channel": "#general",
            "thread_ts": "1712345678.000100",
            "scheduled_at": "2026-04-10T14:30:00Z",
            "text": "Hello team!" * 50,
        }
        result = _summarize_draft_slack_message(content)
        assert result["channel"] == "#general"
        assert result["thread_ts"] == "1712345678.000100"
        assert result["scheduled_at"] == "2026-04-10T14:30:00Z"
        assert len(result["text_preview"]) <= 200

    def test_minimal_content(self):
        result = _summarize_draft_slack_message({"channel": "#dev", "text": "ping"})
        assert result["channel"] == "#dev"
        assert result["text_preview"] == "ping"
        assert result["thread_ts"] is None
        assert result["scheduled_at"] is None

    def test_empty_content(self):
        result = _summarize_draft_slack_message({})
        assert result["title"] == "Slack · ?"
        assert result["channel"] == "?"
        assert result["text_preview"] == ""
        assert result["thread_ts"] is None
        assert result["scheduled_at"] is None

    def test_non_string_text(self):
        result = _summarize_draft_slack_message({"channel": "#dev", "text": 12345})
        assert result["text_preview"] == ""


# ---------------------------------------------------------------------------
# _summarize_draft_task
# ---------------------------------------------------------------------------


class TestSummarizeDraftTask:
    def test_full_content(self):
        content = {
            "name": "Fix login bug",
            "dueAt": "2026-04-15T00:00:00Z",
            "assignees": [{"userId": "u1", "email": "alice@example.com"}, {"userId": "u2", "email": "bob@example.com"}],
            "description": "The login page crashes on mobile" * 20,
        }
        result = _summarize_draft_task(content)
        assert result["name"] == "Fix login bug"
        assert result["due_at"] == "2026-04-15T00:00:00Z"
        assert result["assignee_count"] == 2
        assert len(result["description_preview"]) <= 200

    def test_minimal_content(self):
        result = _summarize_draft_task({"name": "Do thing"})
        assert result["name"] == "Do thing"
        assert result["due_at"] is None
        assert result["assignee_count"] == 0
        assert result["description_preview"] is None

    def test_empty_content(self):
        result = _summarize_draft_task({})
        assert result["title"] == "Untitled task"
        assert result["name"] == "Untitled task"
        assert result["due_at"] is None
        assert result["assignee_count"] == 0

    def test_non_list_assignees(self):
        result = _summarize_draft_task({"name": "X", "assignees": "not-a-list"})
        assert result["assignee_count"] == 0


# ---------------------------------------------------------------------------
# _summarize_automation
# ---------------------------------------------------------------------------


class TestSummarizeAutomation:
    def test_active_with_next_run(self):
        content = {
            "journeyUuid": "journey-123",
            "name": "Hourly check-in",
            "status": "ACTIVE",
            "route": "/agentic-playbooks/journey-123",
            "nextRun": "2026-06-05T14:00:00Z",
        }

        result = _summarize_automation(content)

        assert result["title"] == "Hourly check-in"
        assert result["journey_uuid"] == "journey-123"
        assert result["status"] == "ACTIVE"
        assert result["route"] == "/agentic-playbooks/journey-123"
        assert result["next_run"] == "2026-06-05T14:00:00Z"

    def test_empty_content(self):
        result = _summarize_automation({})
        assert result["title"] == "Untitled automation"
        assert result["status"] == "Unknown"


# ---------------------------------------------------------------------------
# _summarize_draft_plan
# ---------------------------------------------------------------------------


class TestSummarizeDraftPlan:
    @staticmethod
    def _step(index: int, status: str) -> dict[str, object]:
        return {
            "id": f"step_{index}",
            "content": f"Step {index}",
            "status": status,
            "order": index - 1,
        }

    def test_content_schema_enforces_step_contract(self):
        assert get_content_schema("draft_plan") is not None
        normalized = normalize_artifact_content(
            "draft_plan",
            {
                "plan_uuid": "plan-1",
                "version": 1,
                "original_query": "Research the account",
                "steps": [{"id": "step_1", "content": "Gather ARR", "status": "pending", "order": 0}],
            },
        )
        assert normalized["steps"][0]["status"] == "pending"
        normalized_new = normalize_artifact_content(
            "draft_plan",
            {
                "version": 1,
                "title": "Research the account",
                "steps": [{"id": "step_1", "content": "Gather ARR", "status": "pending", "order": 0}],
            },
        )
        assert normalized_new["title"] == "Research the account"
        with pytest.raises(ArtifactContentValidationError):
            normalize_artifact_content(
                "draft_plan",
                {
                    "plan_uuid": "plan-1",
                    "version": 1,
                    "original_query": "Research the account",
                    "steps": [
                        {
                            "id": "step_1",
                            "content": "Gather ARR",
                            "status": "pending",
                            "order": 0,
                            "metadata": {},
                        }
                    ],
                },
            )

    def test_full_content_lists_every_step_with_status(self):
        steps = [self._step(i, "pending") for i in range(1, 8)]
        steps[0]["status"] = "completed"
        steps[1]["status"] = "in_progress"
        content = {"title": "Quarterly Review Plan", "steps": steps}
        result = _summarize_draft_plan(content)
        assert result["title"] == "Quarterly Review Plan"
        assert result["step_count"] == 7
        # All 7 steps enumerated, not truncated to 5.
        assert result["steps"] == [
            "[completed] step_1: Step 1",
            "[in_progress] step_2: Step 2",
            "[pending] step_3: Step 3",
            "[pending] step_4: Step 4",
            "[pending] step_5: Step 5",
            "[pending] step_6: Step 6",
            "[pending] step_7: Step 7",
        ]

    def test_status_only_change_alters_output(self):
        steps = [self._step(1, "pending"), self._step(2, "pending")]
        before = _summarize_draft_plan({"steps": [dict(s) for s in steps]})
        steps[0]["status"] = "completed"
        after = _summarize_draft_plan({"steps": [dict(s) for s in steps]})
        assert before["steps"] != after["steps"]
        assert after["steps"][0] == "[completed] step_1: Step 1"

    def test_falls_back_to_original_query(self):
        result = _summarize_draft_plan({"original_query": "Help me plan", "steps": []})
        assert result["title"] == "Help me plan"
        assert result["step_count"] == 0
        assert result["steps"] == []

    def test_minimal_content(self):
        result = _summarize_draft_plan({"steps": [self._step(1, "in_progress")]})
        assert result["title"] == "Plan"
        assert result["step_count"] == 1
        assert result["steps"] == ["[in_progress] step_1: Step 1"]

    def test_empty_content(self):
        result = _summarize_draft_plan({})
        assert result["title"] == "Plan"
        assert result["step_count"] == 0
        assert result["steps"] == []

    def test_malformed_steps_degrade_gracefully(self):
        content = {"steps": [self._step(1, "pending"), "bad", 123, {"content": "no id or status"}]}
        result = _summarize_draft_plan(content)
        # Non-dict entries are excluded from both the count and the enumeration.
        assert result["step_count"] == 2
        assert result["steps"] == [
            "[pending] step_1: Step 1",
            "[unknown] ?: no id or status",
        ]

    def test_non_list_steps_degrade_gracefully(self):
        result = _summarize_draft_plan({"steps": "not a list"})
        assert result["step_count"] == 0
        assert result["steps"] == []


# ---------------------------------------------------------------------------
# _summarize_report
# ---------------------------------------------------------------------------


class TestSummarizeReport:
    def test_full_content(self):
        content = {
            "title": "Annual Review",
            "content": "# Annual Review\n\nThis report covers..." * 30,
        }
        result = _summarize_report(content)
        assert result["title"] == "Annual Review"
        assert len(result["content_preview"]) <= 200

    def test_minimal_content(self):
        result = _summarize_report({"title": "Brief"})
        assert result["title"] == "Brief"
        assert result["content_preview"] == ""

    def test_empty_content(self):
        result = _summarize_report({})
        assert result["title"] == "Untitled report"
        assert result["content_preview"] == ""


# ---------------------------------------------------------------------------
# _summarize_calendar
# ---------------------------------------------------------------------------


class TestSummarizeCalendar:
    def test_full_content_meetings_key(self):
        content = {
            "meetings": [{"id": "m1"}, {"id": "m2"}],
            "view": "week",
            "start_date": "2026-04-06",
            "end_date": "2026-04-12",
        }
        result = _summarize_calendar(content)
        assert result["meeting_count"] == 2
        assert result["view"] == "week"
        assert result["start_date"] == "2026-04-06"
        assert result["end_date"] == "2026-04-12"

    def test_full_content_items_key(self):
        content = {"items": [{"id": "m1"}], "view": "day"}
        result = _summarize_calendar(content)
        assert result["meeting_count"] == 1
        assert result["view"] == "day"

    def test_meetings_key_takes_precedence_over_items(self):
        content = {"meetings": [{"id": "m1"}], "items": [{"id": "i1"}, {"id": "i2"}]}
        result = _summarize_calendar(content)
        assert result["meeting_count"] == 1

    def test_minimal_content(self):
        result = _summarize_calendar({"view": "month"})
        assert result["meeting_count"] == 0
        assert result["view"] == "month"
        assert result["start_date"] is None
        assert result["end_date"] is None

    def test_empty_content(self):
        result = _summarize_calendar({})
        assert result["meeting_count"] == 0
        assert result["view"] is None

    def test_non_list_meetings(self):
        result = _summarize_calendar({"meetings": "not-a-list"})
        assert result["meeting_count"] == 0


class TestSummarizeMagazine:
    def test_full_content(self):
        html = "<!DOCTYPE html><html><body>Executive sponsor sync and procurement path.</body></html>"
        result = _summarize_magazine(
            {
                "title": "Renewal Room",
                "html": html,
            }
        )

        assert result["title"] == "Renewal Room"
        assert result["subtitle"] == html[:80]
        assert "Executive sponsor sync" in result["content_preview"]

    def test_empty_content(self):
        result = _summarize_magazine({})

        assert result["title"] == "Magazine"
        assert result["subtitle"] is None
        assert result["content_preview"] == ""


class TestSummarizeHtmlCanvas:
    def test_full_content(self):
        result = _summarize_html_canvas(
            {
                "title": "Renewal Snapshot",
                "html": "<section>Executive sponsor sync</section>",
                "source_summary": "Built from account notes.",
            }
        )

        assert result["title"] == "Renewal Snapshot"
        assert result["subtitle"] == "Built from account notes."
        assert "Executive sponsor sync" in result["content_preview"]

    def test_empty_content(self):
        result = _summarize_html_canvas({})

        assert result["title"] == "HTML Canvas"
        assert result["subtitle"] == ""
        assert result["content_preview"] == ""


class TestSummarizeMotionHtmlCanvas:
    def test_full_content(self):
        result = _summarize_motion_html_canvas(
            {
                "title": "Expansion Motion Brief",
                "duration_seconds": 42,
                "frame_count": 4,
                "aspect_ratio": "16:9",
            }
        )

        assert result["title"] == "Expansion Motion Brief"
        assert result["subtitle"] == "42s · 4 frames · 16:9"
        assert result["duration_seconds"] == 42
        assert result["frame_count"] == 4


# ---------------------------------------------------------------------------
# ARTIFACTS registry
# ---------------------------------------------------------------------------


EXPECTED_ARTIFACTS = {
    "draft_email": {
        "label": "Email",
        "icon": "email",
        "default_status": "Draft",
        "in_progress_status": "Composing",
        "actions": {"sent": "sent_at"},
        "requires_review": True,
        "review_resolves_on": ("sent",),
        "default_agents": ["MainAgent", "EmailsAgent"],
        "display_mode": "panel",
    },
    "draft_meeting_invite": {
        "label": "Meeting Invitation",
        "icon": "calendar",
        "default_status": "Draft",
        "in_progress_status": "Composing",
        "actions": {"scheduled": "scheduled_at"},
        "requires_review": True,
        "review_resolves_on": ("scheduled",),
        "default_agents": ["MainAgent", "MeetingsAgent"],
    },
    "draft_slack_message": {
        "label": "Slack Message",
        "icon": "chat",
        "default_status": "Draft",
        "in_progress_status": "Composing",
        "actions": {"sent": "sent_at", "scheduled": "scheduled_at"},
        "requires_review": True,
        "review_resolves_on": ("sent", "scheduled"),
        "default_agents": ["MainAgent"],
        "display_mode": "panel",
    },
    "draft_task": {
        "label": "Task",
        "icon": "checklist",
        "default_status": "Draft",
        "in_progress_status": "Composing",
        "actions": {"created": "created_at"},
        "requires_review": True,
        "review_resolves_on": ("created",),
        "default_agents": ["MainAgent"],
    },
    "automation": {
        "label": "Automation",
        "icon": "agentic-playbook",
        "default_status": "Draft",
        "in_progress_status": "",
        "actions": {},
        "requires_review": False,
        "review_resolves_on": (),
        "default_agents": ["MainAgent"],
        "backend_actions": ("update", "launch", "pause", "resume", "delete", "run_now"),
        "supports_streaming": False,
    },
    "draft_plan": {
        "label": "Plan",
        "icon": "checklist",
        "default_status": "Draft",
        "in_progress_status": "Planning",
        "actions": {},
        "default_agents": ["MainAgent"],
        "supports_streaming": False,
        "auto_open": "on_complete",
    },
    "report": {
        "label": "Report",
        "icon": "description",
        "default_status": "Ready",
        "in_progress_status": "Writing",
        "actions": {"viewed": "viewed_at", "downloaded": "downloaded_at"},
        "default_agents": ["MainAgent"],
    },
    "slack_channel_history": {
        "label": "Slack Channel History",
        "icon": "chat",
        "default_status": "Loaded",
        "in_progress_status": "Loading",
        "default_agents": ["MainAgent"],
    },
    "slack_thread_history": {
        "label": "Slack Thread History",
        "icon": "chat",
        "default_status": "Loaded",
        "in_progress_status": "Loading",
        "default_agents": ["MainAgent"],
    },
    "calendar": {
        "label": "Calendar",
        "icon": "calendar_month",
        "display_mode": "inline",
        "auto_open": "never",
        "default_status": "Loaded",
        "in_progress_status": "Loading",
        "supports_streaming": False,
        "default_agents": ["MainAgent", "MeetingsAgent"],
    },
    "magazine": {
        "label": "Magazine",
        "icon": "article",
        "default_status": "Ready",
        "in_progress_status": "Designing",
        "actions": {"viewed": "viewed_at", "downloaded": "downloaded_at"},
        "default_agents": ["MainAgent"],
        "display_mode": "inline",
        "auto_open": "never",
        "stream_progress": True,
        "stream_result": False,
    },
    "html_canvas": {
        "label": "HTML Canvas",
        "icon": "code_bracket",
        "default_status": "Ready",
        "in_progress_status": "Designing",
        "actions": {"viewed": "viewed_at", "downloaded": "downloaded_at"},
        "default_agents": ["MainAgent"],
        "display_mode": "inline",
        "auto_open": "never",
        "supports_streaming": False,
        "stream_progress": True,
        "stream_result": False,
    },
    "motion_html_canvas": {
        "label": "Motion Canvas",
        "icon": "film",
        "default_status": "Ready",
        "in_progress_status": "Designing",
        "actions": {"viewed": "viewed_at", "downloaded": "downloaded_at"},
        "default_agents": ["MainAgent"],
        "display_mode": "inline",
        "auto_open": "never",
        "supports_streaming": False,
        "stream_progress": True,
        "stream_result": False,
    },
    "podcast_episode": {
        "label": "Podcast Episode",
        "icon": "waveform-lines",
        "default_status": "Ready",
        "in_progress_status": "Producing",
        "actions": {"viewed": "viewed_at", "downloaded": "downloaded_at"},
        "default_agents": ["MainAgent"],
        "display_mode": "inline",
        "auto_open": "never",
        "supports_streaming": False,
        "stream_progress": True,
        "stream_result": False,
    },
}


def _by_name() -> dict:
    from framework.artifacts.defaults import load_artifact_defaults

    return {d.name: d for d in load_artifact_defaults()}


class TestArtifactDefaults:
    def test_all_expected_types_registered(self):
        defaults = _by_name()
        for name in EXPECTED_ARTIFACTS:
            assert name in defaults, f"Missing artifact default: {name}"

    @pytest.mark.parametrize("name,expected", list(EXPECTED_ARTIFACTS.items()))
    def test_artifact_fields(self, name: str, expected: dict):
        spec = _by_name()[name]
        assert spec.name == name
        for field, value in expected.items():
            assert getattr(spec, field) == value, f"{name}.{field}: expected {value!r}, got {getattr(spec, field)!r}"

    def test_all_summarizers_resolve(self):
        from framework.artifacts.summarizers import _SUMMARIZERS

        for name in EXPECTED_ARTIFACTS:
            assert name in _SUMMARIZERS, f"{name} summarizer not registered"

    def test_active_framework_artifacts_target_main_agent(self):
        missing = sorted(
            name for name, spec in _by_name().items() if spec.default_agents and "MainAgent" not in spec.default_agents
        )

        assert missing == []

    def test_specialist_artifacts_target_specialist_agents(self):
        defaults = _by_name()

        assert defaults["draft_email"].default_agents == ["MainAgent", "EmailsAgent"]
        assert defaults["draft_meeting_invite"].default_agents == ["MainAgent", "MeetingsAgent"]
        assert defaults["calendar"].default_agents == ["MainAgent", "MeetingsAgent"]
        assert defaults["tasks_table"].default_agents == ["MainAgent", "TasksAgent"]
        assert defaults["warehouse_query_result"].default_agents == ["MainAgent", "SnowflakeAgent"]

    def test_active_framework_artifacts_have_teaching_body(self):
        missing = sorted(name for name, spec in _by_name().items() if spec.default_agents and not spec.body.strip())

        assert missing == []

    def test_tool_owned_artifact_specs_reject_direct_xml_authoring(self):
        defaults = _by_name()
        expectations = {
            "draft_plan": "planning capability",
            "model_council": "model_council",
            "model_election": "model_election",
        }

        for name, owner in expectations.items():
            body = defaults[name].body.lower()
            assert owner in body
            assert "do not emit" in body

    def test_magazine_declares_progress_updates(self):
        magazine = _by_name()["magazine"]
        assert [step.phase for step in magazine.progress_updates[:3]] == [
            "cover",
            "pull_quotes",
            "feature_spread",
        ]
        assert magazine.progress_update_interval_bytes == 1600

    def test_html_canvas_artifacts_use_shared_progress_defaults(self):
        html_canvas = _by_name()["html_canvas"]
        motion_canvas = _by_name()["motion_html_canvas"]

        assert [step.phase for step in html_canvas.progress_updates[:3]] == [
            "brief",
            "composition",
            "visuals",
        ]
        assert [step.phase for step in motion_canvas.progress_updates[:3]] == [
            "brief",
            "composition",
            "motion",
        ]
        assert artifact_progress_state("html_canvas", index=1) == {
            "progress_phase": "composition",
            "status_label": "Designing the canvas...",
        }
        assert artifact_progress_payload("art_1", "motion_html_canvas", index=2) == {
            "type": "artifact_progress",
            "artifact_id": "art_1",
            "artifact_type": "motion_html_canvas",
            "phase": "motion",
            "status": "Tuning the motion...",
        }
        assert require_artifact_progress_state("html_canvas", index=1) == {
            "progress_phase": "composition",
            "status_label": "Designing the canvas...",
        }
        assert require_artifact_progress_payload("art_1", "motion_html_canvas", index=2) == {
            "type": "artifact_progress",
            "artifact_id": "art_1",
            "artifact_type": "motion_html_canvas",
            "phase": "motion",
            "status": "Tuning the motion...",
        }

    def test_artifact_progress_contract_is_required_for_producing_tools(self):
        with pytest.raises(ArtifactProgressContractError, match="must declare stream_progress and progress_updates"):
            require_artifact_progress_state("draft_email", index=0)
        with pytest.raises(ArtifactProgressContractError, match="must declare stream_progress and progress_updates"):
            require_artifact_progress_payload("art_1", "draft_email", index=0)
        with pytest.raises(ArtifactProgressContractError, match="progress index -1 is negative"):
            require_artifact_progress_state("html_canvas", index=-1)
        with pytest.raises(ArtifactProgressContractError, match="progress index 99 is outside"):
            require_artifact_progress_state("html_canvas", index=99)

    def test_artifact_progress_can_use_tool_owned_updates(self):
        progress_updates = (
            ProgressPhrase(phase="brief", status="Starting the canvas..."),
            ProgressPhrase(phase="composition", status="Designing the canvas..."),
        )

        assert artifact_progress_state_from_updates(progress_updates, index=1, owner_label="create_html_canvas") == {
            "progress_phase": "composition",
            "status_label": "Designing the canvas...",
        }
        assert artifact_progress_payload_from_updates(
            "art_1",
            "html_canvas",
            progress_updates,
            index=0,
            owner_label="create_html_canvas",
        ) == {
            "type": "artifact_progress",
            "artifact_id": "art_1",
            "artifact_type": "html_canvas",
            "phase": "brief",
            "status": "Starting the canvas...",
        }
        with pytest.raises(ArtifactProgressContractError, match="progress index -1 is negative"):
            artifact_progress_state_from_updates(progress_updates, index=-1, owner_label="create_html_canvas")
        with pytest.raises(ArtifactProgressContractError, match="progress index 9 is outside"):
            artifact_progress_state_from_updates(progress_updates, index=9, owner_label="create_html_canvas")
        with pytest.raises(ArtifactProgressContractError, match="create_html_canvas must declare progress_updates"):
            artifact_progress_state_from_updates((), index=0, owner_label="create_html_canvas")

    async def test_advance_artifact_progress_requires_persisted_state(self, monkeypatch):
        monkeypatch.setattr(
            "framework.services.artifact_service.ArtifactService.update_artifact_state",
            AsyncMock(return_value=None),
        )

        with pytest.raises(RuntimeError, match="disappeared while advancing progress"):
            await advance_artifact_progress(
                "art_1",
                "html_canvas",
                0,
                progress_updates=(ProgressPhrase(phase="brief", status="Starting"),),
                owner_label="create_html_canvas",
            )

    def test_truncate_artifact_text_rejects_non_string_values(self):
        assert truncate_artifact_text(None, 20) == ""
        assert truncate_artifact_text(" abc ", 20) == "abc"
        with pytest.raises(ArtifactProgressContractError, match="string or None"):
            truncate_artifact_text({"text": "abc"}, 20)  # type: ignore[arg-type]

    def test_truncate_artifact_text_includes_marker_inside_limit(self):
        truncated = truncate_artifact_text("x" * 30, 20)

        assert len(truncated) == 20
        assert truncated == "x" * 7 + "\n\n[truncated]"
        assert truncate_artifact_text("x" * 30, MIN_TRUNCATED_ARTIFACT_TEXT_LIMIT) == "\n\n[truncated]"

    def test_truncate_artifact_text_rejects_limits_too_small_for_marker(self):
        with pytest.raises(ArtifactProgressContractError, match="limit 12 must fit"):
            truncate_artifact_text("x" * 30, MIN_TRUNCATED_ARTIFACT_TEXT_LIMIT - 1)

    def test_podcast_episode_declares_progress_updates(self):
        podcast = _by_name()["podcast_episode"]

        assert [step.phase for step in podcast.progress_updates] == [
            "script",
            "voiceover",
            "stitching",
            "saving",
            "ready",
        ]
        assert artifact_progress_state("podcast_episode", index=1) == {
            "progress_phase": "voiceover",
            "status_label": "Recording the voiceover...",
        }

    def test_podcast_episode_summary(self):
        result = _summarize_podcast_episode(
            {
                "title": "Renewal Briefing",
                "description": "A quick account recap.",
                "duration_seconds": 185,
                "script": [
                    {"speaker": "A", "text": "Here is the account setup."},
                    {"speaker": "B", "text": "And here is the next move."},
                ],
            }
        )

        assert result["title"] == "Renewal Briefing"
        assert result["subtitle"] == "3 min · A quick account recap."
        assert "account setup" in result["content_preview"]


class TestGroupBContentSchemas:
    """Regression: the 4 real content schemas must enforce their contract.

    Each assertion fails on pristine es/main, where these artifact types
    declared no ``content_schema`` (``get_content_schema`` returned ``None``
    and ``normalize_artifact_content`` was a pass-through).
    """

    def test_report_requires_content(self):
        assert get_content_schema("report") is not None
        with pytest.raises(ArtifactContentValidationError):
            normalize_artifact_content("report", {"title": "No body"})
        normalized = normalize_artifact_content("report", {"content": "# Body"})
        assert normalized["content"] == "# Body"
        assert normalized["title"] == "Report"

    def test_draft_task_priority_literal(self):
        assert get_content_schema("draft_task") is not None
        normalized = normalize_artifact_content("draft_task", {"name": "T", "priority": "high"})
        assert normalized["priority"] == "high"
        with pytest.raises(ArtifactContentValidationError):
            normalize_artifact_content("draft_task", {"name": "T", "priority": "urgent"})

    def test_draft_meeting_invite_attendee_emails_generation_type(self):
        assert get_content_schema("draft_meeting_invite") is not None
        as_list = normalize_artifact_content(
            "draft_meeting_invite",
            {"name": "Sync", "attendeeEmails": ["a@example.com", "b@example.com"]},
        )
        assert as_list["attendeeEmails"] == ["a@example.com", "b@example.com"]
        as_str = normalize_artifact_content(
            "draft_meeting_invite",
            {"name": "Sync", "attendeeEmails": "a@example.com,b@example.com"},
        )
        assert as_str["attendeeEmails"] == "a@example.com,b@example.com"

    def test_warehouse_query_result_ignores_additive_tool_keys(self):
        """A drift-additive key in the raw execute_sql payload must not break rendering.

        The streaming middleware inlines the FULL raw cached tool result into the
        artifact tag, so the content schema validates the tool's dict directly. The
        producer tool lives in a different module; an extra return key it adds later
        must be dropped, not raised as an ArtifactContentValidationError.
        """
        assert get_content_schema("warehouse_query_result") is not None
        tool_result = {
            "records": [{"id": 1, "name": "Acme"}],
            "fields": ["id", "name"],
            "columns": [
                {
                    "name": "id",
                    "type": "NUMBER",
                    "type_family": "numeric",
                    "nullable": False,
                    "comment": "warehouse-added column metadata",  # additive nested key
                }
            ],
            "total": 1,
            "truncated": False,
            "effective_limit": 100,
            "sql_executed": "SELECT id, name FROM accounts LIMIT 100",
            "validation_issues": [],
            "query_id": "01b2c3",
            "dialect": "snowflake",
            "row_count": 1,  # additive top-level key
            "executed_at": "2026-06-27T00:00:00Z",  # additive top-level key
        }
        normalized = normalize_artifact_content("warehouse_query_result", tool_result)
        assert normalized["total"] == 1
        assert normalized["records"] == [{"id": 1, "name": "Acme"}]
        assert normalized["columns"][0]["name"] == "id"
        assert "row_count" not in normalized
        assert "executed_at" not in normalized
        assert "comment" not in normalized["columns"][0]


class TestGroupCSlackNonStreaming:
    """Regression: Slack history artifacts are non-streaming panel results.

    On pristine es/main both defaulted to ``supports_streaming=True`` /
    ``display_mode="panel"``, so the streaming middleware buffered tool-result
    payloads as if they were token-streamed artifacts.
    """

    @pytest.mark.parametrize("type_name", ["slack_channel_history", "slack_thread_history"])
    def test_slack_history_is_panel_and_not_streaming(self, type_name):
        default = get_artifact_default(type_name)
        assert default is not None
        assert default.supports_streaming is False
        assert default.display_mode == "panel"
