"""Tests for the artifact registry: agent normalization, Artifact, artifact(), derive_status()."""

import pytest

from framework.artifacts.artifact import ARTIFACTS, Artifact, _artifact_agents, artifact, derive_status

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


# --- _artifact_agents ---


class TestNormalizeAgents:
    def test_none_returns_empty(self):
        assert _artifact_agents(None) == ()

    def test_single_string(self):
        assert _artifact_agents("AgentA") == ("AgentA",)

    def test_empty_string(self):
        assert _artifact_agents("") == ()

    def test_whitespace_only_string(self):
        assert _artifact_agents("   ") == ()

    def test_list_of_strings(self):
        assert _artifact_agents(["A", "B", "C"]) == ("A", "B", "C")

    def test_list_filters_empty_strings(self):
        assert _artifact_agents(["A", "", "  ", "B"]) == ("A", "B")

    def test_list_strips_whitespace(self):
        assert _artifact_agents(["  X ", " Y"]) == ("X", "Y")

    def test_list_filters_non_strings(self):
        assert _artifact_agents(["A", 123, None, "B"]) == ("A", "B")

    def test_empty_list(self):
        assert _artifact_agents([]) == ()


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
        @artifact(type="report", label="Report", icon="description")
        def summarize(content, _type):
            return {}

        assert "report" in ARTIFACTS
        spec = ARTIFACTS["report"]
        assert spec.type_name == "report"
        assert spec.label == "Report"
        assert spec.icon == "description"
        assert spec.default_status == "Draft"
        assert spec.streaming_status == ""

    def test_custom_options(self):
        @artifact(
            type="email",
            label="Email",
            icon="email",
            default_status="Unsent",
            streaming_status="Writing...",
            actions={"sent": "sent_at"},
            supports_streaming=False,
            display_mode="inline",
            agent=["AgentA", "AgentB"],
        )
        def summarize(content, _type):
            """Custom prompt"""
            return {}

        spec = ARTIFACTS["email"]
        assert spec.default_status == "Unsent"
        assert spec.streaming_status == "Writing..."
        assert spec.actions == {"sent": "sent_at"}
        assert spec.supports_streaming is False
        assert spec.display_mode == "inline"
        assert spec.prompt == "Custom prompt"
        assert spec.agents == ("AgentA", "AgentB")

    def test_duplicate_overwrites(self):
        @artifact(type="dup", label="First", icon="a")
        def _summarize_first(content, _type):
            return {}

        @artifact(type="dup", label="Second", icon="b")
        def _summarize_second(content, _type):
            return {}

        assert ARTIFACTS["dup"].label == "Second"
        assert ARTIFACTS["dup"].icon == "b"

    def test_actions_none_becomes_empty_dict(self):
        @artifact(type="t", label="L", icon="i", actions=None)
        def summarize(content, _type):
            return {}

        assert ARTIFACTS["t"].actions == {}

    def test_agent_normalization_applied(self):
        @artifact(type="t", label="L", icon="i", agent="Solo")
        def summarize(content, _type):
            return {}

        assert ARTIFACTS["t"].agents == ("Solo",)

    def test_docstring_without_agent_warns(self, monkeypatch):
        """A teaching docstring is only meaningful if someone reads it — warn
        when agent targeting is missing so a typo doesn't drop the teaching."""
        from framework.artifacts import artifact as artifact_module
        from framework.logging import enhanced_logger

        warnings: list[tuple[str, tuple]] = []

        class _Recorder:
            def warning(self, fmt, *args, **_):
                warnings.append((fmt, args))

        monkeypatch.setattr(enhanced_logger, "get_logger", lambda: _Recorder())
        monkeypatch.setattr(artifact_module, "get_logger", lambda: _Recorder(), raising=False)

        @artifact(type="warn_case", label="W", icon="w")
        def summarize(content, _type):
            """**Warn case:** `<warn_case>...</warn_case>`"""
            return {}

        matched = [w for w in warnings if "agent=" in w[0] and w[1] and w[1][0] == "warn_case"]
        assert matched, f"expected a warning mentioning 'agent=' and 'warn_case'; got {warnings}"

    def test_no_docstring_no_agent_is_silent(self, monkeypatch):
        """Tool-result-only artifacts (no docstring, no agent) don't warn."""
        from framework.logging import enhanced_logger

        warnings: list[str] = []

        class _Recorder:
            def warning(self, fmt, *args, **_):
                warnings.append(fmt % args if args else fmt)

        monkeypatch.setattr(enhanced_logger, "get_logger", lambda: _Recorder())

        @artifact(type="silent_case", label="S", icon="s")
        def summarize(content, _type):
            return {}

        assert not any("silent_case" in w for w in warnings)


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
