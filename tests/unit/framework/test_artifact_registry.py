"""Tests for the artifact registry: _normalize_agents, Artifact, artifact(), derive_status()."""

import pytest

from framework.artifacts.artifact import ARTIFACTS, Artifact, _normalize_agents, artifact, derive_status

pytestmark = [pytest.mark.unit, pytest.mark.smoke]


def _dummy_summarizer(_data: dict, text: str) -> dict:
    return {"summary": text}


@pytest.fixture(autouse=True)
def _isolate_artifacts():
    """Back up and restore the global ARTIFACTS dict around every test."""
    snapshot = dict(ARTIFACTS)
    ARTIFACTS.clear()
    yield
    ARTIFACTS.clear()
    ARTIFACTS.update(snapshot)


# --- _normalize_agents ---


class TestNormalizeAgents:
    def test_none_returns_empty(self):
        assert _normalize_agents(None) == ()

    def test_single_string(self):
        assert _normalize_agents("AgentA") == ("AgentA",)

    def test_empty_string(self):
        assert _normalize_agents("") == ()

    def test_whitespace_only_string(self):
        assert _normalize_agents("   ") == ()

    def test_list_of_strings(self):
        assert _normalize_agents(["A", "B", "C"]) == ("A", "B", "C")

    def test_list_filters_empty_strings(self):
        assert _normalize_agents(["A", "", "  ", "B"]) == ("A", "B")

    def test_list_strips_whitespace(self):
        assert _normalize_agents(["  X ", " Y"]) == ("X", "Y")

    def test_list_filters_non_strings(self):
        assert _normalize_agents(["A", 123, None, "B"]) == ("A", "B")

    def test_empty_list(self):
        assert _normalize_agents([]) == ()


# --- Artifact dataclass ---


class TestArtifact:
    def _make(self, **overrides):
        defaults = {
            "type_name": "test_type",
            "label": "TEST LABEL",
            "icon": "icon",
            "summarizer": _dummy_summarizer,
            "default_status": "Draft",
            "streaming_status": "Generating...",
        }
        defaults.update(overrides)
        return Artifact(**defaults)

    def test_inline_title_sentence_cases(self):
        a = self._make(label="MY REPORT")
        assert a.inline_title == "My report"

    def test_inline_title_single_char(self):
        a = self._make(label="X")
        assert a.inline_title == "X"

    def test_inline_title_two_chars(self):
        a = self._make(label="AB")
        assert a.inline_title == "Ab"

    def test_default_prompt_format(self):
        a = self._make(type_name="email", label="Email")
        assert a.default_prompt == ('**Email:**\n`<email>...</email>`\nTo revise: add `id="art_xxx"` attribute.')

    def test_frozen(self):
        a = self._make()
        with pytest.raises(AttributeError):
            a.label = "changed"

    def test_defaults(self):
        a = self._make()
        assert a.actions == {}
        assert a.supports_streaming is True
        assert a.display_mode == "panel"
        assert a.prompt is None
        assert a.agents == ()


# --- artifact() registration ---


class TestArtifactRegistration:
    def test_basic_registration(self):
        artifact(
            type="report",
            label="Report",
            icon="description",
            summarizer=_dummy_summarizer,
        )
        assert "report" in ARTIFACTS
        spec = ARTIFACTS["report"]
        assert spec.type_name == "report"
        assert spec.label == "Report"
        assert spec.icon == "description"
        assert spec.default_status == "Draft"
        assert spec.streaming_status == ""

    def test_custom_options(self):
        artifact(
            type="email",
            label="Email",
            icon="email",
            summarizer=_dummy_summarizer,
            default_status="Unsent",
            streaming_status="Writing...",
            actions={"sent": "sent_at"},
            supports_streaming=False,
            display_mode="inline",
            prompt="Custom prompt",
            agent=["AgentA", "AgentB"],
        )
        spec = ARTIFACTS["email"]
        assert spec.default_status == "Unsent"
        assert spec.streaming_status == "Writing..."
        assert spec.actions == {"sent": "sent_at"}
        assert spec.supports_streaming is False
        assert spec.display_mode == "inline"
        assert spec.prompt == "Custom prompt"
        assert spec.agents == ("AgentA", "AgentB")

    def test_duplicate_overwrites(self):
        artifact(type="dup", label="First", icon="a", summarizer=_dummy_summarizer)
        artifact(type="dup", label="Second", icon="b", summarizer=_dummy_summarizer)
        assert ARTIFACTS["dup"].label == "Second"
        assert ARTIFACTS["dup"].icon == "b"

    def test_actions_none_becomes_empty_dict(self):
        artifact(type="t", label="L", icon="i", summarizer=_dummy_summarizer, actions=None)
        assert ARTIFACTS["t"].actions == {}

    def test_agent_normalization_applied(self):
        artifact(type="t", label="L", icon="i", summarizer=_dummy_summarizer, agent="Solo")
        assert ARTIFACTS["t"].agents == ("Solo",)


# --- derive_status ---


class TestDeriveStatus:
    def _spec(self, actions, default_status="Draft"):
        return Artifact(
            type_name="x",
            label="X",
            icon="x",
            summarizer=_dummy_summarizer,
            default_status=default_status,
            streaming_status="",
            actions=actions,
        )

    def test_no_actions_returns_default(self):
        spec = self._spec(actions={})
        assert derive_status(spec, {}) == "Draft"

    def test_no_matching_state_returns_default(self):
        spec = self._spec(actions={"sent": "sent_at", "approved": "approved_at"})
        assert derive_status(spec, {}) == "Draft"

    def test_falsy_values_skipped(self):
        spec = self._spec(actions={"sent": "sent_at"})
        assert derive_status(spec, {"sent": None}) == "Draft"
        assert derive_status(spec, {"sent": ""}) == "Draft"
        assert derive_status(spec, {"sent": 0}) == "Draft"

    def test_last_truthy_action_wins(self):
        spec = self._spec(actions={"sent": "sent_at", "approved": "approved_at"})
        assert derive_status(spec, {"sent": True, "approved": True}) == "approved"

    def test_first_action_only(self):
        spec = self._spec(actions={"sent": "sent_at", "approved": "approved_at"})
        assert derive_status(spec, {"sent": True, "approved": False}) == "sent"

    def test_custom_default(self):
        spec = self._spec(actions={}, default_status="Pending")
        assert derive_status(spec, {}) == "Pending"

    def test_middle_action_truthy(self):
        spec = self._spec(actions={"drafted": "d", "sent": "s", "approved": "a"})
        assert derive_status(spec, {"drafted": True, "sent": True, "approved": False}) == "sent"
