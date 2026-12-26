"""Tests for filesystem-based artifact discovery + the @artifact decorator.

Covers:
- ``@artifact`` decorator writes atomically to ``_SUMMARIZERS``, ``_DEFAULTS``,
  and ``_STRICT_TYPES``.
- Docstring becomes the teaching prompt (``ArtifactDefault.body``).
- Duplicate registration and non-callable targets fail loudly.
- ``load_artifact_defaults(root=tmp_path)`` walks ``<type>/ARTIFACT.py`` fixtures
  and skips underscore-prefixed folders.
- Strict-mode discovery raises on malformed fixtures; default logs-and-skips.
- ``get_summarizer`` raises KeyError for strict types with missing summarizers.
"""

from __future__ import annotations

from pathlib import Path
import sys

import pytest

from agentflow_core import content_paths


def _spy_on_logger_warnings(monkeypatch, module) -> list[str]:
    """Intercept calls to ``module.logger.warning`` and return the captured
    message list. EnhancedLogger binds its stderr handler at import time, so
    pytest's capsys/capfd can miss messages — spying on the call is simplest.
    """
    captured: list[str] = []
    original = module.logger.warning

    def spy(msg, *args, **kwargs):
        captured.append(msg)
        return original(msg, *args, **kwargs)

    monkeypatch.setattr(module.logger, "warning", spy)
    return captured


@pytest.fixture
def isolated_registries():
    """Snapshot the module-level artifact registries and restore after the test.

    The @artifact decorator mutates global state; each test needs a clean slate
    so stray registrations don't leak between cases.
    """
    from agentflow_core.artifacts import defaults
    from agentflow_core.artifacts.defaults import _DEFAULTS
    from agentflow_core.artifacts.specs import (
        _CONTENT_SCHEMAS,
        _EVENT_ACTIONS,
        _EVENT_FOLLOW_UP_ACTIONS,
        _EVENT_SCHEMAS,
        _STATE_SCHEMAS,
    )
    from agentflow_core.artifacts.summarizers import _STRICT_TYPES, _SUMMARIZERS

    saved_summarizers = dict(_SUMMARIZERS)
    saved_strict = set(_STRICT_TYPES)
    saved_defaults = dict(_DEFAULTS)
    saved_discovered_roots = defaults._discovery.roots
    saved_event_actions = dict(_EVENT_ACTIONS)
    saved_event_follow_up_actions = dict(_EVENT_FOLLOW_UP_ACTIONS)
    saved_event_schemas = {k: dict(v) for k, v in _EVENT_SCHEMAS.items()}
    saved_content_schemas = dict(_CONTENT_SCHEMAS)
    saved_state_schemas = dict(_STATE_SCHEMAS)
    saved_discovered_modules = {
        name: mod
        for name, mod in sys.modules.items()
        if name.startswith(("framework.artifacts._discovered.", "agentflow_core.artifacts._discovered."))
    }

    yield

    _SUMMARIZERS.clear()
    _SUMMARIZERS.update(saved_summarizers)
    _STRICT_TYPES.clear()
    _STRICT_TYPES.update(saved_strict)
    _DEFAULTS.clear()
    _DEFAULTS.update(saved_defaults)
    defaults._discovery.roots = saved_discovered_roots
    _EVENT_ACTIONS.clear()
    _EVENT_ACTIONS.update(saved_event_actions)
    _EVENT_FOLLOW_UP_ACTIONS.clear()
    _EVENT_FOLLOW_UP_ACTIONS.update(saved_event_follow_up_actions)
    _EVENT_SCHEMAS.clear()
    _EVENT_SCHEMAS.update(saved_event_schemas)
    _CONTENT_SCHEMAS.clear()
    _CONTENT_SCHEMAS.update(saved_content_schemas)
    _STATE_SCHEMAS.clear()
    _STATE_SCHEMAS.update(saved_state_schemas)
    for name in list(sys.modules):
        if (
            name.startswith(("framework.artifacts._discovered.", "agentflow_core.artifacts._discovered."))
            and name not in saved_discovered_modules
        ):
            del sys.modules[name]


def _write_artifact_py(dir_path: Path, body: str) -> Path:
    dir_path.mkdir(parents=True, exist_ok=True)
    f = dir_path / "ARTIFACT.py"
    f.write_text(body)
    return f


# ---------------------------------------------------------------------------
# @artifact decorator
# ---------------------------------------------------------------------------


class TestArtifactDecorator:
    def test_registers_to_all_three_stores(self, isolated_registries):
        from agentflow_core.artifacts import artifact
        from agentflow_core.artifacts.defaults import _DEFAULTS
        from agentflow_core.artifacts.summarizers import _STRICT_TYPES, _SUMMARIZERS

        @artifact(description="Test fixture artifact.", name="test_decorator_basic", label="Test")
        def summarize(content):
            """**Test:** `<test_decorator_basic><x>...</x></test_decorator_basic>`"""
            return {"x": content.get("x")}

        assert "test_decorator_basic" in _SUMMARIZERS
        assert "test_decorator_basic" in _STRICT_TYPES
        assert "test_decorator_basic" in _DEFAULTS

    def test_docstring_becomes_teaching_body(self, isolated_registries):
        from agentflow_core.artifacts import artifact
        from agentflow_core.artifacts.defaults import _DEFAULTS

        # The common docstring shape: first line inline with opening ``"""``,
        # later lines indented to match the source. The decorator must strip
        # the source indentation so the LLM doesn't see ragged indentation.
        @artifact(description="Test fixture artifact.", name="test_docstring", label="Test")
        def summarize(content):
            """**Test:**
            `<test_docstring><x>...</x></test_docstring>`
            Required: x.
            """
            return {}

        default = _DEFAULTS["test_docstring"]
        # Every line must be flush-left (no common leading whitespace surviving).
        for line in default.body.splitlines():
            assert not line.startswith(" "), f"stray indent on line: {line!r}"
        assert default.body.startswith("**Test:**")
        assert "Required: x." in default.body

    def test_authored_type_needs_a_teaching_body(self, isolated_registries):
        from agentflow_core.artifacts import artifact
        from agentflow_core.artifacts.defaults import _DEFAULTS

        with pytest.raises(ValueError, match="teaching body is empty"):

            @artifact(description="Test fixture artifact.", name="test_empty_doc", label="Test")
            def summarize(content):
                return {}

        @artifact(description="Test fixture artifact.", name="test_tool_doc", label="Test", llm_authored=False)
        def summarize_tool_produced(content):
            return {}

        default = _DEFAULTS["test_tool_doc"]
        assert default.body == ""
        assert default.default_agents == ["MainAgent"]
        assert "test_empty_doc" not in _DEFAULTS

    def test_metadata_kwargs_propagate(self, isolated_registries):
        from agentflow_core.artifacts import StateAction, artifact
        from agentflow_core.artifacts.defaults import _DEFAULTS

        @artifact(
            name="test_metadata",
            label="Full Meta",
            icon="sparkles",
            default_status="Ready",
            in_progress_status="Loading",
            actions={"viewed": StateAction(timestamp_key="viewed_at")},
            supports_streaming=False,
            display_mode="inline",
            description="Explicit Level-1 catalog summary.",
            agent=["MainAgent", "Research"],
        )
        def summarize(content):
            """Fixture tag contract."""
            return {}

        d = _DEFAULTS["test_metadata"]
        assert d.label == "Full Meta"
        assert d.icon == "sparkles"
        assert d.default_status == "Ready"
        assert d.in_progress_status == "Loading"
        assert d.actions == {"viewed": "viewed_at"}
        assert d.supports_streaming is False
        assert d.display_mode == "inline"
        assert d.description == "Explicit Level-1 catalog summary."
        assert d.default_agents == ["MainAgent", "Research"]
        assert d.summarizer_name == "test_metadata"

    def test_description_is_required(self, isolated_registries):
        """description is the Level-1 catalog summary — it must be supplied
        explicitly and fail loudly, never silently fall back to the label.
        Omitting it entirely is a required-keyword TypeError from Python."""
        from agentflow_core.artifacts import artifact

        with pytest.raises(TypeError, match="description"):

            @artifact(name="test_desc_required", label="The Label")
            def summarize(content):
                """Fixture tag contract."""
                return {}

    @pytest.mark.parametrize("legacy_keyword", ["artifact_type", "type"])
    def test_legacy_identifier_keywords_are_rejected(self, isolated_registries, legacy_keyword):
        from agentflow_core.artifacts import artifact

        with pytest.raises(TypeError, match="unexpected keyword argument"):
            artifact(**{legacy_keyword: "legacy_name", "label": "Legacy", "description": "Fixture."})

    def test_blank_description_is_rejected(self, isolated_registries):
        from agentflow_core.artifacts import artifact

        with pytest.raises(ValueError, match="requires a non-empty description"):

            @artifact(description="   ", name="test_desc_blank", label="The Label")
            def summarize(content):
                """Fixture tag contract."""
                return {}

    def test_artifact_accepts_single_agent_default(self, isolated_registries):
        from agentflow_core.artifacts import artifact
        from agentflow_core.artifacts.defaults import _DEFAULTS

        @artifact(
            description="Test fixture artifact.",
            name="test_agent_single_name",
            label="Test",
            agent="MainAgent",
        )
        def summarize(content):
            """Fixture tag contract."""
            return {}

        assert _DEFAULTS["test_agent_single_name"].default_agents == ["MainAgent"]

    def test_artifact_keeps_explicit_empty_agent_list(self, isolated_registries):
        from agentflow_core.artifacts import artifact
        from agentflow_core.artifacts.defaults import _DEFAULTS

        @artifact(description="Test fixture artifact.", name="test_agent_opt_out", label="Test", agent=[])
        def summarize(content):
            """Fixture tag contract."""
            return {}

        assert _DEFAULTS["test_agent_opt_out"].default_agents == []

    def test_artifact_accepts_specialist_only_defaults(self, isolated_registries):
        from agentflow_core.artifacts import artifact
        from agentflow_core.artifacts.defaults import _DEFAULTS

        @artifact(
            description="Test fixture artifact.",
            name="test_agent_specific",
            label="Test",
            agent=["RecordsAgent"],
        )
        def summarize(content):
            """Fixture tag contract."""
            return {}

        assert _DEFAULTS["test_agent_specific"].default_agents == ["RecordsAgent"]

    def test_artifact_rejects_malformed_agent_defaults(self, isolated_registries):
        from agentflow_core.artifacts import artifact

        with pytest.raises(ValueError, match="canonical agent name"):

            @artifact(
                description="Test fixture artifact.",
                name="test_agent_whitespace",
                label="Test",
                agent=[" MainAgent "],
            )
            def summarize_whitespace(content):
                """Fixture tag contract."""
                return {}

        with pytest.raises(ValueError, match="duplicate 'MainAgent'"):

            @artifact(
                description="Test fixture artifact.",
                name="test_agent_duplicate",
                label="Test",
                agent=["MainAgent", "MainAgent"],
            )
            def summarize_duplicate(content):
                """Fixture tag contract."""
                return {}

    def test_duplicate_type_raises(self, isolated_registries):
        from agentflow_core.artifacts import artifact

        @artifact(description="Test fixture artifact.", name="test_dup", label="Test")
        def first(content):
            """Fixture tag contract."""
            return {}

        with pytest.raises(ValueError, match="Duplicate @artifact registration"):

            @artifact(description="Test fixture artifact.", name="test_dup", label="Test")
            def second(content):
                """Fixture tag contract."""
                return {}

    def test_reregistering_same_function_is_noop(self, isolated_registries):
        from agentflow_core.artifacts import artifact
        from agentflow_core.artifacts.summarizers import _SUMMARIZERS

        def summarize(content):
            """Fixture tag contract."""
            return {}

        decorated = artifact(description="Test fixture artifact.", name="test_reregister", label="Test")(summarize)
        # Re-applying the decorator with the same function must not raise.
        decorated_again = artifact(description="Test fixture artifact.", name="test_reregister", label="Test")(
            summarize
        )
        assert decorated is summarize
        assert decorated_again is summarize
        assert _SUMMARIZERS["test_reregister"] is summarize

    @pytest.mark.parametrize(
        "bad_type",
        [
            "",  # empty
            "UpperCase",  # uppercase
            "with-hyphen",  # hyphen not allowed (would break XML tag pairing)
            "with space",  # whitespace
            "with.dot",  # dot
            "a" * 65,  # exceeds 64 char limit
        ],
    )
    def test_type_validation_rejects_invalid_names(self, isolated_registries, bad_type: str):
        from agentflow_core.artifacts import artifact

        with pytest.raises(ValueError):
            artifact(
                description="Test fixture artifact.", name=bad_type, label="x"
            )  # rejected at decorator call, before fn is seen

    def test_empty_label_rejected(self, isolated_registries):
        from agentflow_core.artifacts import artifact

        with pytest.raises(ValueError, match="non-empty label"):
            artifact(description="Test fixture artifact.", name="ok_name", label="")


# ---------------------------------------------------------------------------
# Teaching-body resolution: exactly one authored source.
# ---------------------------------------------------------------------------


class TestTeachingBodyResolution:
    def test_ambiguous_teaching_body_is_rejected_then_corrected(self, isolated_registries, tmp_path: Path):
        source = _write_artifact_py(
            tmp_path / "fromfile_type",
            '''
from agentflow_core.artifacts import artifact


@artifact(description="Fixture artifact.", name="fromfile_type", label="FromFile")
def summarize(content, _type):
    """docstring should be ignored when PROMPT.md is present."""
    return {}
''',
        )
        (tmp_path / "fromfile_type" / "PROMPT.md").write_text(
            "**From File:** `<fromfile_type><x>...</x></fromfile_type>` — authored in PROMPT.md.\n",
            encoding="utf-8",
        )

        from agentflow_core.artifacts.defaults import load_artifact_defaults

        with pytest.raises(ValueError, match="exactly one place"):
            load_artifact_defaults(root=tmp_path)
        source.write_text(
            source.read_text().replace('    """docstring should be ignored when PROMPT.md is present."""\n', "")
        )
        defaults = load_artifact_defaults(root=tmp_path)
        fixture = next(d for d in defaults if d.name == "fromfile_type")
        assert "authored in PROMPT.md" in fixture.body
        assert "docstring should be ignored" not in fixture.body

    def test_docstring_is_fallback_when_prompt_md_missing(self, isolated_registries, tmp_path: Path):
        _write_artifact_py(
            tmp_path / "doconly_type",
            '''
from agentflow_core.artifacts import artifact


@artifact(description="Fixture artifact.", name="doconly_type", label="DocOnly")
def summarize(content, _type):
    """**DocOnly:** docstring used when no PROMPT.md."""
    return {}
''',
        )

        from agentflow_core.artifacts.defaults import load_artifact_defaults

        defaults = load_artifact_defaults(root=tmp_path)
        fixture = next(d for d in defaults if d.name == "doconly_type")
        assert "docstring used when no PROMPT.md" in fixture.body

    def test_empty_body_when_neither_source_has_content(self, isolated_registries, tmp_path: Path):
        _write_artifact_py(
            tmp_path / "empty_type",
            """
from agentflow_core.artifacts import artifact


@artifact(description="Fixture artifact.", name="empty_type", label="Empty", llm_authored=False)
def summarize(content, _type):
    return {}
""",
        )

        from agentflow_core.artifacts.defaults import load_artifact_defaults

        defaults = load_artifact_defaults(root=tmp_path)
        fixture = next(d for d in defaults if d.name == "empty_type")
        assert fixture.body == ""


# ---------------------------------------------------------------------------
# get_summarizer fail-loud
# ---------------------------------------------------------------------------


class TestGetSummarizerStrict:
    def test_strict_type_with_no_summarizer_raises(self, isolated_registries):
        from agentflow_core.artifacts.summarizers import _STRICT_TYPES, get_summarizer

        _STRICT_TYPES.add("ghost_type")
        with pytest.raises(KeyError, match="declared strict"):
            get_summarizer("ghost_type")

    def test_unknown_non_strict_type_warns_and_passthrough(self, isolated_registries, monkeypatch):
        from agentflow_core.artifacts import summarizers

        warnings = _spy_on_logger_warnings(monkeypatch, summarizers)

        fn = summarizers.get_summarizer("unknown_but_not_strict")
        result = fn({"a": 1})

        assert result == {"title": "Artifact content", "preview": {"a": "1"}}
        assert any("No summarizer registered" in m for m in warnings)

    def test_none_name_returns_passthrough(self):
        from agentflow_core.artifacts.summarizers import get_summarizer

        fn = get_summarizer(None)
        assert fn({"a": 1}) == {"title": "Artifact content", "preview": {"a": "1"}}

    def test_registered_type_wins_over_strict(self, isolated_registries):
        # Type in both _SUMMARIZERS and _STRICT_TYPES → the summarizer wins;
        # no KeyError.
        from agentflow_core.artifacts.summarizers import _STRICT_TYPES, _SUMMARIZERS, get_summarizer

        def summarize(content):
            return {"ok": True}

        _SUMMARIZERS["both_strict_and_registered"] = summarize
        _STRICT_TYPES.add("both_strict_and_registered")

        assert get_summarizer("both_strict_and_registered")({}) == {"ok": True}


# ---------------------------------------------------------------------------
# Strict-on-register contract for tool-sourced artifacts: @artifact declares
# the type and the sibling register_cached_tool() call wires the _REGISTRY
# entry so the artifact summarizer doubles as the tool-result summarizer.
# ---------------------------------------------------------------------------


class TestRegisterCachedToolArtifact:
    def test_register_cached_tool_writes_registry(self, isolated_registries):
        # register_cached_tool wires the tool name to the same summarizer
        # used by @artifact, so one ARTIFACT.py declares both concerns.
        from agentflow_core.artifacts import artifact
        from agentflow_core.artifacts.summarizers import _STRICT_TYPES, _SUMMARIZERS
        from agentflow_core.tools.result_summarizers import _REGISTRY, TTL_CRM, register_cached_tool

        @artifact(description="Test fixture artifact.", name="cache_ref_fixture", label="Cache Ref Fixture")
        def summarize(content):
            """Stub teaching prompt."""
            return {}

        register_cached_tool(tool_name="get_cache_ref_fixture", summarizer=summarize)

        try:
            assert "cache_ref_fixture" in _SUMMARIZERS
            assert "cache_ref_fixture" in _STRICT_TYPES
            config = _REGISTRY["get_cache_ref_fixture"]
            assert config.summarizer is summarize
            assert config.ttl_seconds == TTL_CRM
        finally:
            _REGISTRY.pop("get_cache_ref_fixture", None)

    def test_register_cached_tool_rejects_duplicate(self, isolated_registries):
        from agentflow_core.tools.result_summarizers import _REGISTRY, register_cached_tool

        def summarize(content):
            return {}

        register_cached_tool(tool_name="dup_fixture", summarizer=summarize)
        try:
            with pytest.raises(ValueError, match="dup_fixture"):
                register_cached_tool(tool_name="dup_fixture", summarizer=summarize)
        finally:
            _REGISTRY.pop("dup_fixture", None)


# ---------------------------------------------------------------------------
# Filesystem walker: load_artifact_defaults(root=...)
# ---------------------------------------------------------------------------


class TestFilesystemDiscovery:
    @pytest.mark.parametrize(
        ("view", "example", "error"),
        [
            ("", None, "Missing .*EXAMPLE.json"),
            (None, "{}", "Missing .*VIEW.a2mdx"),
            ("", "{\n]", "EXAMPLE.json:2: Expecting property name"),
            ("", "[]", "EXAMPLE.json:1: expected a JSON object"),
            ('<Unknown id="x" />', "{}", "VIEW.a2mdx:5 .*component 'Unknown' is not in the basic catalog"),
            ('<Text id="x">{{/name}}</Text>', "{}", "VIEW.a2mdx:5 .*missing example data: /name"),
            ('<Icon id="x" name="star" />', "{}", "VIEW.a2mdx:5 .*Icon requires a label"),
        ],
    )
    def test_invalid_packaged_view_stops_discovery(
        self, isolated_registries, monkeypatch, tmp_path, view, example, error
    ):
        from agentflow_core.artifacts.defaults import load_artifact_defaults
        from agentflow_core.content_sources.registry import LoadedExtension, extension_registry
        from agentflow_core.extensions import AgentFlowExtension

        extension = AgentFlowExtension(id="card-pack", version="1.0.0", content_root=tmp_path)
        monkeypatch.setattr(extension_registry, "list", lambda: (LoadedExtension("cards", extension),))
        folder = tmp_path / "artifacts" / "fixture_card"
        _write_artifact_py(folder, "raise AssertionError('invalid view registered')")
        if view is not None:
            (folder / "VIEW.a2mdx").write_text(f'@surface demo\n\n@root\n<Column id="root">\n{view}\n</Column>')
        if example is not None:
            (folder / "EXAMPLE.json").write_text(example)

        with pytest.raises(ValueError, match=f"Extension 'card-pack', artifact 'fixture_card'.*{error}"):
            load_artifact_defaults(root=folder.parent)

    def test_walks_root_and_imports_artifact_py(self, isolated_registries, tmp_path: Path):
        _write_artifact_py(
            tmp_path / "fixture_type",
            '''
from agentflow_core.artifacts import artifact


@artifact(description="Fixture artifact.", name="fixture_type", label="Fixture")
def summarize(content):
    """**Fixture:** teaching prompt for tests."""
    return {"x": content.get("x")}
''',
        )

        from agentflow_core.artifacts.defaults import load_artifact_defaults
        from agentflow_core.artifacts.summarizers import _STRICT_TYPES, _SUMMARIZERS

        defaults = load_artifact_defaults(root=tmp_path)
        names = {d.name for d in defaults}
        assert "fixture_type" in names
        assert "fixture_type" in _SUMMARIZERS
        assert "fixture_type" in _STRICT_TYPES

        fixture = next(d for d in defaults if d.name == "fixture_type")
        assert fixture.label == "Fixture"
        assert (fixture.mdx_source, fixture.example_data, fixture.supports_streaming) == (None, None, True)
        assert "teaching prompt" in fixture.body

    def test_underscore_folders_are_skipped(self, isolated_registries, tmp_path: Path):
        _write_artifact_py(
            tmp_path / "_template",
            '''
from agentflow_core.artifacts import artifact


@artifact(description="Fixture artifact.", name="should_not_register", label="Template")
def summarize(content):
    """stub"""
    return {}
''',
        )

        from agentflow_core.artifacts.defaults import load_artifact_defaults
        from agentflow_core.artifacts.summarizers import _SUMMARIZERS

        load_artifact_defaults(root=tmp_path)
        assert "should_not_register" not in _SUMMARIZERS

    def test_missing_artifact_py_raises(self, isolated_registries, tmp_path: Path):
        (tmp_path / "no_py_file").mkdir()

        from agentflow_core.artifacts.defaults import load_artifact_defaults

        with pytest.raises(ValueError, match="Missing ARTIFACT.py"):
            load_artifact_defaults(root=tmp_path)

    def test_import_failure_raises(self, isolated_registries, tmp_path: Path):
        _write_artifact_py(tmp_path / "broken", "raise RuntimeError('boom')")

        from agentflow_core.artifacts.defaults import load_artifact_defaults

        with pytest.raises(RuntimeError, match="boom"):
            load_artifact_defaults(root=tmp_path)

    def test_rescan_is_idempotent(self, isolated_registries, tmp_path: Path, monkeypatch):
        _write_artifact_py(
            tmp_path / "idempotent",
            '''
from agentflow_core.artifacts import artifact


@artifact(description="Fixture artifact.", name="idempotent", label="Idempotent")
def summarize(content):
    """stub"""
    return {}
''',
        )

        from agentflow_core.artifacts import defaults as artifact_defaults_module
        from agentflow_core.artifacts.defaults import _DEFAULTS, load_artifact_defaults

        warnings = _spy_on_logger_warnings(monkeypatch, artifact_defaults_module)
        first = load_artifact_defaults(root=tmp_path)
        first_count = sum(1 for d in first if d.name == "idempotent")
        second = load_artifact_defaults(root=tmp_path)
        second_count = sum(1 for d in second if d.name == "idempotent")

        assert first_count == 1
        assert second_count == 1
        assert "idempotent" in _DEFAULTS
        assert not any("idempotent" in message and "shadows" in message for message in warnings)

    def test_misnamed_artifact_can_be_corrected_without_leaving_a_phantom_type(
        self, isolated_registries, tmp_path: Path
    ):
        from agentflow_core.artifacts.defaults import load_artifact_defaults

        source = _write_artifact_py(
            tmp_path / "renamed_folder",
            """
from agentflow_core.artifacts import artifact


@artifact(description="Fixture artifact.", name="wrong_name", label="Mismatched")
def summarize(content):
    '''Fixture tag contract.'''
    return {}
""",
        )

        with pytest.raises(ValueError, match="renamed_folder"):
            load_artifact_defaults(root=tmp_path)

        source.write_text(source.read_text().replace("wrong_name", "renamed_folder"))
        types = {row.name for row in load_artifact_defaults(root=tmp_path)}
        assert "renamed_folder" in types
        assert "wrong_name" not in types

    def test_nonexistent_root_returns_list_without_raising(self, isolated_registries, tmp_path: Path):
        from agentflow_core.artifacts.defaults import load_artifact_defaults

        # Point at a dir that doesn't exist — walker should just skip and
        # return whatever's already in _DEFAULTS without raising.
        before = load_artifact_defaults(root=tmp_path)
        defaults = load_artifact_defaults(root=tmp_path / "does_not_exist")
        assert defaults == before


# ---------------------------------------------------------------------------
# External content roots: the default (no-root) call loads base roots,
# framework roots, and extension roots in first-wins order.
# ---------------------------------------------------------------------------


class TestExternalRootsUnion:
    def test_distinct_extension_artifact_sources_fail_instead_of_dropping_the_second(
        self, isolated_registries, monkeypatch, tmp_path
    ):
        from agentflow_core.artifacts import defaults
        from agentflow_core.content_sources import ContentCollisionError

        roots = [tmp_path / "first", tmp_path / "second"]
        for root, label in zip(roots, ("First", "Second"), strict=True):
            _write_artifact_py(
                root / "collision_type",
                f'''
from agentflow_core.artifacts import artifact
@artifact(name="collision_type", description="Fixture.", label="{label}")
def summarize(content):
    """Fixture artifact teaching prompt."""
    return {{"label": "{label}"}}
''',
            )
        enabled = [roots[0]]
        monkeypatch.setattr(content_paths, "base_content_roots", lambda _kind: ())
        monkeypatch.setattr(content_paths, "extension_content_roots", lambda _kind: enabled)
        monkeypatch.setattr(defaults, "default_artifacts_root", lambda: tmp_path / "empty")
        defaults.load_artifact_defaults()
        defaults.load_artifact_defaults()
        enabled.append(roots[1])
        with pytest.raises(ContentCollisionError, match="Duplicate extension artifact 'collision_type'"):
            defaults.load_artifact_defaults()
        assert defaults._DEFAULTS["collision_type"].label == "First"

    def test_default_call_imports_extension_roots(self, isolated_registries, monkeypatch, tmp_path: Path):
        extension_root = tmp_path / "extension" / "artifacts"
        _write_artifact_py(
            extension_root / "extension_only_type",
            '''
from agentflow_core.artifacts import artifact


@artifact(description="Fixture artifact.", name="extension_only_type", label="Extension")
def summarize(content):
    """Extension-shipped artifact."""
    return {}
''',
        )

        from agentflow_core.artifacts.defaults import load_artifact_defaults

        monkeypatch.setattr(content_paths, "extension_content_roots", lambda _kind: [extension_root])

        names = {d.name for d in load_artifact_defaults()}
        assert "extension_only_type" in names, (
            "Extension artifact should appear when load_artifact_defaults() is called without root"
        )

    def test_framework_wins_on_extension_name_collision(self, isolated_registries, monkeypatch, tmp_path: Path):
        # ``register_default`` uses setdefault, so whichever ARTIFACT.py registers
        # first keeps the slot. Framework scans before extensions in the default
        # path, so an extension artifact with a colliding name is dropped.
        extension_root = tmp_path / "extension" / "artifacts"
        _write_artifact_py(
            extension_root / "shadowed_type",
            '''
from agentflow_core.artifacts import artifact


@artifact(description="Fixture artifact.", name="shadowed_type", label="Extension Version")
def summarize(content):
    """Extension attempt to shadow a framework artifact."""
    return {"extension": True}
''',
        )

        from agentflow_core.artifacts import defaults as artifact_defaults_module
        from agentflow_core.artifacts.defaults import _DEFAULTS, ArtifactDefault, load_artifact_defaults

        # Pretend the framework root already registered ``shadowed_type``.
        _DEFAULTS["shadowed_type"] = ArtifactDefault(
            name="shadowed_type",
            description="Framework version.",
            body="Framework body.",
            label="Framework",
            icon="",
        )
        # The extension-shadow branch logs a WARN before short-circuiting;
        # we don't assert on log output here (covered by a dedicated test
        # below) — just make sure the extension scan is treated as such so
        # the shadow path fires.
        # Block the real framework scan so only the extension root runs during
        # this test — otherwise the real framework directory pollutes _DEFAULTS.
        monkeypatch.setattr(artifact_defaults_module, "default_artifacts_root", lambda: tmp_path / "empty_framework")
        monkeypatch.setattr(content_paths, "extension_content_roots", lambda _kind: [extension_root])

        load_artifact_defaults()

        assert _DEFAULTS["shadowed_type"].label == "Framework", (
            "Framework default must win over extension @artifact for the same type"
        )

    def test_extension_shadow_emits_warn(self, isolated_registries, monkeypatch, tmp_path: Path):
        """Artifacts must log a WARN on extension-root collisions.

        Before this fix the shadow was silent — ``_import_artifact_module``
        short-circuited on ``sys.modules`` cache and ``register_default``
        short-circuited on ``setdefault``, so content packs whose artifact names
        happened to collide with a framework entry had their code dropped
        with zero log trail.
        """
        from agentflow_core.artifacts import defaults as artifact_defaults_module
        from agentflow_core.artifacts.defaults import _DEFAULTS, ArtifactDefault, load_artifact_defaults

        # Seed ``shadowed_type`` as if framework already registered it.
        _DEFAULTS["shadowed_type"] = ArtifactDefault(
            name="shadowed_type",
            description="Framework",
            body="",
            label="FW",
            icon="",
        )

        # Extension root declares the same type name. Its ARTIFACT.py body
        # doesn't matter — we never import it on the shadow path.
        extension_root = tmp_path / "extension" / "artifacts"
        _write_artifact_py(
            extension_root / "shadowed_type",
            '"""placeholder; shadow branch should short-circuit before import."""',
        )

        # Block the real framework scan so we only exercise the extension branch.
        monkeypatch.setattr(artifact_defaults_module, "default_artifacts_root", lambda: tmp_path / "empty_framework")
        monkeypatch.setattr(content_paths, "extension_content_roots", lambda _kind: [extension_root])

        warnings = _spy_on_logger_warnings(monkeypatch, artifact_defaults_module)
        load_artifact_defaults()

        assert any("shadowed_type" in m and "shadows" in m for m in warnings), (
            f"Expected a shadow WARN for the extension artifact; got: {warnings}"
        )

    def test_different_root_same_name_still_warns_after_import(self, isolated_registries, monkeypatch, tmp_path: Path):
        base_root = tmp_path / "base" / "artifacts"
        extension_root = tmp_path / "extension" / "artifacts"
        framework_root = tmp_path / "framework" / "artifacts"
        framework_root.mkdir(parents=True)
        _write_artifact_py(
            base_root / "shadowed_type",
            '''
from agentflow_core.artifacts import artifact


@artifact(description="Fixture artifact.", name="shadowed_type", label="Base Version")
def summarize(content):
    """Base artifact."""
    return {"base": True}
''',
        )
        _write_artifact_py(
            extension_root / "shadowed_type",
            '''
from agentflow_core.artifacts import artifact


@artifact(description="Fixture artifact.", name="shadowed_type", label="Extension Version")
def summarize(content):
    """Extension artifact."""
    return {"extension": True}
''',
        )

        from agentflow_core.artifacts import defaults as artifact_defaults_module
        from agentflow_core.artifacts.defaults import _DEFAULTS, load_artifact_defaults

        monkeypatch.setattr(content_paths, "base_content_roots", lambda _kind: [base_root])
        monkeypatch.setattr(artifact_defaults_module, "default_artifacts_root", lambda: framework_root)
        monkeypatch.setattr(content_paths, "extension_content_roots", lambda _kind: [extension_root])

        warnings = _spy_on_logger_warnings(monkeypatch, artifact_defaults_module)
        load_artifact_defaults()

        assert _DEFAULTS["shadowed_type"].label == "Base Version"
        assert any("shadowed_type" in m and "shadows" in m for m in warnings), (
            f"Expected a shadow WARN for the extension artifact; got: {warnings}"
        )

    def test_base_wins_on_framework_name_collision(self, isolated_registries, monkeypatch, tmp_path: Path):
        base_root = tmp_path / "base" / "artifacts"
        _write_artifact_py(
            base_root / "shadowed_type",
            '''
from agentflow_core.artifacts import artifact


@artifact(description="Fixture artifact.", name="shadowed_type", label="Base Version")
def summarize(content):
    """Base replacement for a framework artifact."""
    return {"base": True}
''',
        )

        from agentflow_core.artifacts import defaults as artifact_defaults_module
        from agentflow_core.artifacts.defaults import _DEFAULTS, load_artifact_defaults

        framework_root = tmp_path / "framework" / "artifacts"
        _write_artifact_py(
            framework_root / "shadowed_type",
            '''
from agentflow_core.artifacts import artifact


@artifact(description="Fixture artifact.", name="shadowed_type", label="Framework")
def summarize(content):
    """Framework artifact the base content replaces."""
    return {"framework": True}
''',
        )
        monkeypatch.setattr(content_paths, "base_content_roots", lambda _kind: [base_root])
        monkeypatch.setattr(artifact_defaults_module, "default_artifacts_root", lambda: framework_root)
        monkeypatch.setattr(content_paths, "extension_content_roots", lambda _kind: ())

        load_artifact_defaults()

        assert _DEFAULTS["shadowed_type"].label == "Base Version"

    def test_no_external_roots_yields_framework_only(self, isolated_registries, monkeypatch):
        from agentflow_core.artifacts import defaults as artifact_defaults_module
        from agentflow_core.artifacts.defaults import load_artifact_defaults

        monkeypatch.setattr(content_paths, "base_content_roots", lambda _kind: ())
        monkeypatch.setattr(content_paths, "extension_content_roots", lambda _kind: ())

        framework_only = {
            d.name for d in load_artifact_defaults(root=artifact_defaults_module.default_artifacts_root())
        }
        default_call = {d.name for d in load_artifact_defaults()}

        assert framework_only == default_call


def test_core_draft_email_artifact_is_owned_by_main_agent(isolated_registries):
    from agentflow_core.artifacts.defaults import _DEFAULTS, default_artifacts_root, load_artifact_defaults

    load_artifact_defaults(root=default_artifacts_root())

    assert _DEFAULTS["draft_email"].default_agents == ["MainAgent"]


def test_unknown_artifact_reads_bound_discovery_and_notice_new_roots(isolated_registries, monkeypatch, tmp_path):
    """Tenant types avoid repeated filesystem scans without hiding new extensions or discovery errors."""
    from dataclasses import replace

    from agentflow_core.artifacts import defaults
    from agentflow_core.artifacts.action_metadata import resolve_artifact_action_surface
    from agentflow_core.artifacts.catalog import Artifact

    framework_root = tmp_path / "framework"
    framework_root.mkdir()
    extension_root = tmp_path / "extension"
    monkeypatch.setattr(defaults._discovery, "roots", None)
    monkeypatch.setattr(content_paths, "base_content_roots", lambda _kind: [])
    monkeypatch.setattr(defaults, "default_artifacts_root", lambda: framework_root)
    monkeypatch.setattr(content_paths, "extension_content_roots", lambda _kind: [])
    scanned = []
    original = defaults.scan_artifact_root

    def scan(root, **kwargs):
        scanned.append(root)
        return original(root, **kwargs)

    monkeypatch.setattr(defaults, "scan_artifact_root", scan)
    row = Artifact(
        id="tenant-id",
        name="example",
        label="Example",
        description="",
        icon="file",
        body="",
        default_status="draft",
        in_progress_status="streaming",
        supports_streaming=False,
    )
    inline = replace(row, name="tenant_custom_inline", display_mode="inline")
    assert defaults.get_artifact_runtime_config(inline)["auto_open"] == "never"
    for size in (1, 50):
        for index in range(size):
            name = f"tenant_custom_{index}"
            assert defaults.get_artifact_runtime_config(replace(row, name=name)) == {
                "auto_open": "on_complete",
                "stream_progress": False,
                "stream_result": False,
            }
            surface = resolve_artifact_action_surface(name, {"published": "published_at"})
            assert surface.state_actions == {"published": "published_at"}
            assert surface.action_names == ("published",)
        assert scanned == [framework_root]
    _write_artifact_py(
        extension_root / "late_discovery_fixture",
        """
from agentflow_core.artifacts import artifact

@artifact(description="Late extension", name="late_discovery_fixture", label="Late", stream_result=False)
def summarize(content, _type):
    '''Fixture tag contract.'''
    return {}
""",
    )
    monkeypatch.setattr(content_paths, "extension_content_roots", lambda _kind: [extension_root])
    discovered = defaults.get_artifact_default("late_discovery_fixture")
    assert discovered is not None and discovered.stream_result is False
    assert scanned == [framework_root, framework_root, extension_root]
    assert (
        defaults.get_artifact_runtime_config(replace(row, name="late_discovery_fixture", supports_streaming=True))[
            "stream_result"
        ]
        is False
    )
    assert defaults.get_artifact_default("still_a_tenant_custom_type") is None
    assert len(scanned) == 3

    # Explicit startup/author discovery must still validate files added to an existing root.
    _write_artifact_py(extension_root / "invalid_discovery_fixture", "raise ValueError('invalid artifact definition')")
    with pytest.raises(ValueError, match="invalid artifact definition"):
        defaults.load_artifact_defaults()
