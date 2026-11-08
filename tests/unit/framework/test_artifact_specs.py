"""Tests for artifact type specs: summarizers."""

import json
from unittest.mock import AsyncMock

import pytest

from framework.artifacts.defaults import ProgressPhrase, get_artifact_default, load_artifact_defaults
from framework.artifacts.progress import (
    MIN_TRUNCATED_ARTIFACT_TEXT_LIMIT,
    ArtifactProgressContractError,
    ArtifactResultDelta,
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
from framework.database.base import ArtifactData
from framework.models.executable import Event
from framework.utils.sse import event_to_public_dict

# Trigger filesystem discovery so each ``artifacts/<type>/ARTIFACT.py`` fires
# its ``@artifact`` decorator and registers its summarizer in _SUMMARIZERS.
# In production this runs during tenant_bootstrap; tests don't hit that path.
load_artifact_defaults()

_summarize_draft_plan = get_summarizer("draft_plan")
_summarize_report = get_summarizer("report")
_summarize_magazine = get_summarizer("magazine")
_summarize_html_canvas = get_summarizer("html_canvas")
_summarize_motion_html_canvas = get_summarizer("motion_html_canvas")
_summarize_podcast_episode = get_summarizer("podcast_episode")
_summarize_model_council = get_summarizer("model_council")
_summarize_model_election = get_summarizer("model_election")


def test_artifact_decorator_requires_exact_backend_route_ownership():
    with pytest.raises(ValueError, match="must exactly match backend_actions"):

        @artifact(
            name="missing_backend_route",
            label="Missing backend route",
            description="Invalid backend route ownership contract.",
            backend_actions=("apply",),
        )
        def _summarize(_content: dict) -> dict:
            return {}


def test_artifact_decorator_rejects_invalid_policy_metadata():
    with pytest.raises(ValueError, match="server_managed_content_keys"):

        @artifact(
            name="invalid_managed_key",
            label="Invalid managed key",
            description="Invalid managed content policy contract.",
            server_managed_content_keys=("bad key",),
        )
        def _summarize(_content: dict) -> dict:
            return {}

    with pytest.raises(ValueError, match="default_export_format"):

        @artifact(
            name="invalid_export_default",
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
            name="invalid_cache_ref_normalizer",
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
            name="async_cache_ref_normalizer",
            label="Async cache ref normalizer",
            description="Invalid asynchronous cache result transform contract.",
            cache_ref_normalizer=_async_normalizer,
        )
        def _summarize_async(_content: dict) -> dict:
            return {}


def test_artifact_owned_policy_preserves_current_runtime_contracts():
    defaults = _by_name()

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
            "synthesis": "Use a staged rollout.",
        }
    )

    assert preview["rounds"] == 4
    assert preview["max_turns"] == 9
    assert preview["orchestration_mode"] == "directed"
    assert preview["deliberation_style"] == "skeptical"
    assert preview["judgment_type"] == ["majority_opinion", "dissenting_opinion"]
    assert preview["council_names"] == ["Hypatia"]
    assert preview["preview"] == "Use a staged rollout."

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
            "turns": [{"round": 1, "speaker": "Socrates", "argument": "Ship after the staged pilot."}],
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
    assert preview["preview"] == ["Socrates: Ship after the staged pilot."]


@pytest.mark.asyncio
async def test_live_snapshot_hash_matches_http_content_and_survives_event_serialization():
    from app.endpoints._artifact_response import artifact_to_response

    artifact = ArtifactData(
        id="art_live_1",
        artifact_type="tenant_custom_artifact",
        conversation_id="conv_live",
        content={"title": "Older snapshot"},
    )
    content = {"title": "Partial"}
    payload = artifact_result_delta_payload(
        artifact=artifact,
        artifact_id="art_live_1",
        artifact_type="tenant_custom_artifact",
        conversation_id="conv_live",
        content=content,
        state={"stream_status": "executing"},
    )
    response = await artifact_to_response(artifact.model_copy(update={"content": content}))
    old_response = await artifact_to_response(artifact)
    assert payload["content"] == content
    assert payload["content_hash"] == response.content_hash
    assert payload["content_hash"] != old_response.content_hash
    event = Event.delta(call_id="tool_live", content=payload, root_call_id="root_live")
    assert event_to_public_dict(event)["content"]["content_hash"] == response.content_hash
    legacy = {key: value for key, value in payload.items() if key != "content_hash"}
    assert ArtifactResultDelta.model_validate(legacy).content_hash is None


def test_custom_instance_title_is_in_the_live_artifact_preview():
    title = "Alex Riviera Membership Freeze Form"
    payload = artifact_result_delta_payload(
        artifact_id="art_freeze",
        artifact_type="custom_artifact_98705d6be83a40cb8ceafda448265210",
        conversation_id="conv_freeze",
        content={"name": "Alex Riviera", "title": title},
    )
    assert payload["preview"] == {"title": title}
    assert payload["content"] == {"name": "Alex Riviera", "title": title}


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

    assert payload["type"] == "artifact_result_delta"
    assert payload["artifact_id"] == "art_live_1"
    assert payload["content"] == {"title": "Partial"}
    assert "preview" not in payload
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
        assert result["preview"] == [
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
        assert before["preview"] != after["preview"]
        assert after["preview"][0] == "[completed] step_1: Step 1"

    def test_falls_back_to_original_query(self):
        result = _summarize_draft_plan({"original_query": "Help me plan", "steps": []})
        assert result["title"] == "Help me plan"
        assert result["step_count"] == 0
        assert result["preview"] == []

    def test_minimal_content(self):
        result = _summarize_draft_plan({"steps": [self._step(1, "in_progress")]})
        assert result["title"] == "Plan"
        assert result["step_count"] == 1
        assert result["preview"] == ["[in_progress] step_1: Step 1"]

    def test_empty_content(self):
        result = _summarize_draft_plan({})
        assert result["title"] == "Plan"
        assert result["step_count"] == 0
        assert result["preview"] == []

    def test_malformed_steps_degrade_gracefully(self):
        content = {"steps": [self._step(1, "pending"), "bad", 123, {"content": "no id or status"}]}
        result = _summarize_draft_plan(content)
        # Non-dict entries are excluded from both the count and the enumeration.
        assert result["step_count"] == 2
        assert result["preview"] == [
            "[pending] step_1: Step 1",
            "[unknown] ?: no id or status",
        ]

    def test_non_list_steps_degrade_gracefully(self):
        result = _summarize_draft_plan({"steps": "not a list"})
        assert result["step_count"] == 0
        assert result["preview"] == []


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


class TestSummarizeMagazine:
    def test_full_content(self):
        html = (
            "<html><head><title>Private title</title><style>.secret{}</style></head><body>"
            "<script>const data = '<h2>Script heading</h2>'; const markup = '<script>'; "
            "const hidden = '<h2>False heading</h2>';</script>"
            "<!-- <h2>Commented heading</h2> -->"
            "<template><h2>Template heading</h2></template>"
            "<noscript><h2>Noscript heading</h2></noscript>"
            '<h1 title="a>b">Renewal outlook</h1><h2>Procurement path</h2>'
            "<p>Executive sponsor sync.</p></body></html>"
        )
        payload = artifact_result_delta_payload(
            artifact_id="art_preview_test",
            artifact_type="magazine",
            conversation_id="conv_preview_test",
            content={"title": "Renewal Room", "html": html},
        )
        result = payload["preview"]

        assert result["title"] == "Renewal Room"
        assert result["subtitle"] == "2 sections · 7 words"
        assert result["preview"] == "Renewal outlook\nProcurement path"
        assert "<" not in result["preview"]
        assert "Commented heading" not in result["preview"]
        assert "Script heading" not in result["preview"]
        assert "False heading" not in result["preview"]
        assert "Template heading" not in result["preview"]
        assert "Noscript heading" not in result["preview"]
        assert "Private title" not in result["preview"]

    def test_empty_content(self):
        result = _summarize_magazine({})

        assert result["title"] == "Magazine"
        assert result["subtitle"] is None
        assert result["preview"] == ""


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
        assert result["preview"] == "Executive sponsor sync"

    def test_empty_content(self):
        result = _summarize_html_canvas({})

        assert result["title"] == "HTML Canvas"
        assert result["subtitle"] == ""
        assert result["preview"] == ""


class TestSummarizeMotionHtmlCanvas:
    def test_full_content(self):
        result = _summarize_motion_html_canvas(
            {
                "title": "Expansion Motion Brief",
                "html": (
                    "<!doctype html><html><head><title>Private motion title</title>"
                    "<script>document.body.innerHTML = 'Private script text';</script></head><body>"
                    "<main data-motion-canvas><section><h1>Expansion signal</h1></section>"
                    "<section><h2>Next move</h2></section></main></body></html>"
                ),
                "duration_seconds": 42,
                "frame_count": 4,
                "aspect_ratio": "16:9",
            }
        )

        assert result["title"] == "Expansion Motion Brief"
        assert result["subtitle"] == "42s · 4 frames · 16:9"
        assert result["duration_seconds"] == 42
        assert result["frame_count"] == 4
        assert result["preview"] == "Expansion signal\nNext move"


# ---------------------------------------------------------------------------
# ARTIFACTS registry
# ---------------------------------------------------------------------------


EXPECTED_ARTIFACTS = {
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
    def test_calendar_artifact_is_not_registered_in_core(self):
        # The Syncly meetings/calendar domain lives in the extension repo;
        # core registers no calendar artifact type.
        assert "calendar" not in _by_name()

    @pytest.mark.parametrize("name,expected", list(EXPECTED_ARTIFACTS.items()))
    def test_artifact_fields(self, name: str, expected: dict):
        spec = _by_name()[name]
        assert spec.name == name
        for field, value in expected.items():
            assert getattr(spec, field) == value, f"{name}.{field}: expected {value!r}, got {getattr(spec, field)!r}"

    def test_customer_artifacts_target_main_agent(self):
        missing = sorted(
            name
            for name, spec in _by_name().items()
            if name not in {"draft_artifact_renderer", "draft_skill", "draft_tool"}
            and spec.default_agents
            and "MainAgent" not in spec.default_agents
        )

        assert missing == []

    def test_custom_artifact_draft_targets_dedicated_authoring_agent(self):
        assert _by_name()["draft_artifact_renderer"].default_agents == ["ArtifactAuthorAgent", "MainAgent"]

    def test_specialist_artifacts_target_specialist_agents(self):
        defaults = _by_name()

        assert defaults["warehouse_query_result"].default_agents == ["MainAgent"]

    def test_active_framework_artifacts_have_teaching_body(self):
        missing = sorted(name for name, spec in _by_name().items() if spec.default_agents and not spec.body.strip())

        assert missing == []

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
            require_artifact_progress_state("report", index=0)
        with pytest.raises(ArtifactProgressContractError, match="must declare stream_progress and progress_updates"):
            require_artifact_progress_payload("art_1", "report", index=0)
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
        assert "account setup" in result["preview"]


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


def test_required_derived_outputs_are_rejected_at_registration_before_authoring():
    from pydantic import BaseModel

    class InvalidContent(BaseModel):
        text: str
        word_count: int

    async def prepare(content):
        return {**content, "word_count": len(content["text"].split())}

    with pytest.raises(ValueError, match="Derived content fields must be declared in content_schema with defaults"):
        artifact(
            name="invalid_required_derived_output",
            label="Invalid derived output",
            description="Reject output-only fields that prevent validating a new input document.",
            content_schema=InvalidContent,
            content_preparer=prepare,
            derived_content_keys=("word_count",),
            supports_streaming=False,
        )


@pytest.mark.parametrize("chart_type", ["bar", "scatter", "bubble", "heatmap"])
def test_report_chart_rows_use_the_shared_component_validation_before_persistence(chart_type: str) -> None:
    numeric = chart_type in {"scatter", "bubble"}
    spec = {
        "type": chart_type,
        "rows": [{"x": 1 if numeric else "Apr", "y": 0.25, "size": 25}],
        "series": [{"key": "y", "label": "Share"}],
        "label_key": "x",
    }
    if chart_type == "bubble":
        spec["size_key"] = "size"
    markdown = "```chart\n" + json.dumps(spec) + "\n```"
    assert normalize_artifact_content("report", {"content": markdown})["content"] == markdown
    if chart_type == "bubble":
        missing_size = {key: value for key, value in spec.items() if key != "size_key"}
        with pytest.raises(ArtifactContentValidationError) as missing:
            normalize_artifact_content("report", {"content": "```chart\n" + json.dumps(missing_size) + "\n```"})
        assert "requires attributes: size_key" in missing.value.feedback
    spec["rows"][0]["y"] = "0.25"
    with pytest.raises(ArtifactContentValidationError) as error:
        normalize_artifact_content("report", {"content": "```chart\n" + json.dumps(spec) + "\n```"})
    assert "finite number" in error.value.feedback
