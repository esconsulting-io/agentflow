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
    from framework.artifacts.defaults import _DEFAULTS
    from framework.artifacts.summarizers import _STRICT_TYPES, _SUMMARIZERS

    saved_summarizers = dict(_SUMMARIZERS)
    saved_strict = set(_STRICT_TYPES)
    saved_defaults = dict(_DEFAULTS)
    saved_discovered_modules = {
        name: mod for name, mod in sys.modules.items() if name.startswith("framework.artifacts._discovered.")
    }

    yield

    _SUMMARIZERS.clear()
    _SUMMARIZERS.update(saved_summarizers)
    _STRICT_TYPES.clear()
    _STRICT_TYPES.update(saved_strict)
    _DEFAULTS.clear()
    _DEFAULTS.update(saved_defaults)
    for name in list(sys.modules):
        if name.startswith("framework.artifacts._discovered.") and name not in saved_discovered_modules:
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
        from framework.artifacts import artifact
        from framework.artifacts.defaults import _DEFAULTS
        from framework.artifacts.summarizers import _STRICT_TYPES, _SUMMARIZERS

        @artifact(type="test_decorator_basic", label="Test")
        def summarize(content, _type):
            """**Test:** `<test_decorator_basic><x>...</x></test_decorator_basic>`"""
            return {"x": content.get("x")}

        assert "test_decorator_basic" in _SUMMARIZERS
        assert "test_decorator_basic" in _STRICT_TYPES
        assert "test_decorator_basic" in _DEFAULTS

    def test_docstring_becomes_teaching_body(self, isolated_registries):
        from framework.artifacts import artifact
        from framework.artifacts.defaults import _DEFAULTS

        # The common docstring shape: first line inline with opening ``"""``,
        # later lines indented to match the source. The decorator must strip
        # the source indentation so the LLM doesn't see ragged indentation.
        @artifact(type="test_docstring", label="Test")
        def summarize(content, _type):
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

    def test_empty_docstring_becomes_empty_body(self, isolated_registries):
        from framework.artifacts import artifact
        from framework.artifacts.defaults import _DEFAULTS

        @artifact(type="test_empty_doc", label="Test")
        def summarize(content, _type):
            return {}

        default = _DEFAULTS["test_empty_doc"]
        assert default.body == ""

    def test_metadata_kwargs_propagate(self, isolated_registries):
        from framework.artifacts import artifact
        from framework.artifacts.defaults import _DEFAULTS

        @artifact(
            type="test_metadata",
            label="Full Meta",
            icon="sparkles",
            default_status="Ready",
            streaming_status="Loading",
            actions={"viewed": "viewed_at"},
            supports_streaming=False,
            display_mode="inline",
            description="Explicit description overrides label fallback.",
            agent=["MainAgent", "Research"],
        )
        def summarize(content, _type):
            return {}

        d = _DEFAULTS["test_metadata"]
        assert d.label == "Full Meta"
        assert d.icon == "sparkles"
        assert d.default_status == "Ready"
        assert d.streaming_status == "Loading"
        assert d.actions == {"viewed": "viewed_at"}
        assert d.supports_streaming is False
        assert d.display_mode == "inline"
        assert d.description == "Explicit description overrides label fallback."
        assert d.default_agents == ["MainAgent", "Research"]
        assert d.summarizer_name == "test_metadata"

    def test_description_defaults_to_label(self, isolated_registries):
        from framework.artifacts import artifact
        from framework.artifacts.defaults import _DEFAULTS

        @artifact(type="test_desc_default", label="The Label")
        def summarize(content, _type):
            return {}

        d = _DEFAULTS["test_desc_default"]
        assert d.description == "The Label"

    def test_duplicate_type_raises(self, isolated_registries):
        from framework.artifacts import artifact

        @artifact(type="test_dup", label="Test")
        def first(content, _type):
            return {}

        with pytest.raises(ValueError, match="Duplicate @artifact registration"):

            @artifact(type="test_dup", label="Test")
            def second(content, _type):
                return {}

    def test_reregistering_same_function_is_noop(self, isolated_registries):
        from framework.artifacts import artifact
        from framework.artifacts.summarizers import _SUMMARIZERS

        def summarize(content, _type):
            return {}

        decorated = artifact(type="test_reregister", label="Test")(summarize)
        # Re-applying the decorator with the same function must not raise.
        decorated_again = artifact(type="test_reregister", label="Test")(summarize)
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
        from framework.artifacts import artifact

        with pytest.raises(ValueError):
            artifact(type=bad_type, label="x")  # rejected at decorator call, before fn is seen

    def test_empty_label_rejected(self, isolated_registries):
        from framework.artifacts import artifact

        with pytest.raises(ValueError, match="non-empty label"):
            artifact(type="ok_name", label="")


# ---------------------------------------------------------------------------
# get_summarizer fail-loud
# ---------------------------------------------------------------------------


class TestGetSummarizerStrict:
    def test_strict_type_with_no_summarizer_raises(self, isolated_registries):
        from framework.artifacts.summarizers import _STRICT_TYPES, get_summarizer

        _STRICT_TYPES.add("ghost_type")
        with pytest.raises(KeyError, match="declared strict"):
            get_summarizer("ghost_type")

    def test_unknown_non_strict_type_warns_and_passthrough(self, isolated_registries, monkeypatch):
        from framework.artifacts import summarizers

        warnings = _spy_on_logger_warnings(monkeypatch, summarizers)

        fn = summarizers.get_summarizer("unknown_but_not_strict")
        result = fn({"a": 1}, "unknown_but_not_strict")

        assert result == {"a": 1}  # passthrough
        assert any("No summarizer registered" in m for m in warnings)

    def test_none_name_returns_passthrough(self):
        from framework.artifacts.summarizers import get_summarizer

        fn = get_summarizer(None)
        assert fn({"a": 1}, "anything") == {"a": 1}

    def test_registered_type_wins_over_strict(self, isolated_registries):
        # Type in both _SUMMARIZERS and _STRICT_TYPES → the summarizer wins;
        # no KeyError.
        from framework.artifacts.summarizers import _STRICT_TYPES, _SUMMARIZERS, get_summarizer

        def summarize(content, _type):
            return {"ok": True}

        _SUMMARIZERS["both_strict_and_registered"] = summarize
        _STRICT_TYPES.add("both_strict_and_registered")

        assert get_summarizer("both_strict_and_registered")({}, "x") == {"ok": True}


# ---------------------------------------------------------------------------
# Strict-on-register contract for the legacy @register_summarizer decorator
# and the cache-ref tool registration helper.
# ---------------------------------------------------------------------------


class TestRegisterSummarizerStrict:
    def test_register_summarizer_also_marks_strict(self, isolated_registries):
        from framework.artifacts.summarizers import _STRICT_TYPES, _SUMMARIZERS, register_summarizer

        @register_summarizer("legacy_style")
        def summarize(content, _type):
            return {}

        assert "legacy_style" in _SUMMARIZERS
        assert "legacy_style" in _STRICT_TYPES

    def test_cache_ref_registration_marks_strict(self, isolated_registries):
        # _register_cache_ref_artifact writes summarizer + default + strict
        # atomically; verify the strict side-effect.
        from framework.artifacts.summarizers import _STRICT_TYPES, _SUMMARIZERS
        from framework.decorators.tool import _register_cache_ref_artifact

        def summarize(content, _type):
            return {}

        _register_cache_ref_artifact(
            tool_name="get_cache_ref_fixture",
            tool_label="Get Cache Ref Fixture",
            tool_icon="sparkles",
            summarizer_fn=summarize,
            target_agents=None,
        )

        # tool name "get_cache_ref_fixture" → artifact name "cache_ref_fixture".
        assert "cache_ref_fixture" in _SUMMARIZERS
        assert "cache_ref_fixture" in _STRICT_TYPES


# ---------------------------------------------------------------------------
# Filesystem walker: load_artifact_defaults(root=...)
# ---------------------------------------------------------------------------


class TestFilesystemDiscovery:
    def test_walks_root_and_imports_artifact_py(self, isolated_registries, tmp_path: Path):
        _write_artifact_py(
            tmp_path / "fixture_type",
            '''
from framework.artifacts import artifact


@artifact(type="fixture_type", label="Fixture")
def summarize(content, _type):
    """**Fixture:** teaching prompt for tests."""
    return {"x": content.get("x")}
''',
        )

        from framework.artifacts.defaults import load_artifact_defaults
        from framework.artifacts.summarizers import _STRICT_TYPES, _SUMMARIZERS

        defaults = load_artifact_defaults(root=tmp_path)
        names = {d.name for d in defaults}
        assert "fixture_type" in names
        assert "fixture_type" in _SUMMARIZERS
        assert "fixture_type" in _STRICT_TYPES

        fixture = next(d for d in defaults if d.name == "fixture_type")
        assert fixture.label == "Fixture"
        assert "teaching prompt" in fixture.body

    def test_underscore_folders_are_skipped(self, isolated_registries, tmp_path: Path):
        _write_artifact_py(
            tmp_path / "_template",
            '''
from framework.artifacts import artifact


@artifact(type="should_not_register", label="Template")
def summarize(content, _type):
    """stub"""
    return {}
''',
        )

        from framework.artifacts.defaults import load_artifact_defaults
        from framework.artifacts.summarizers import _SUMMARIZERS

        load_artifact_defaults(root=tmp_path)
        assert "should_not_register" not in _SUMMARIZERS

    def test_missing_artifact_py_is_silent_in_default_mode(self, isolated_registries, tmp_path: Path, monkeypatch):
        # Empty <type>/ folders are benign (e.g. scaffolded before the
        # ARTIFACT.py is written). Default mode must not spam warnings.
        from framework.artifacts import defaults

        (tmp_path / "no_py_file").mkdir()
        warnings = _spy_on_logger_warnings(monkeypatch, defaults)

        defaults.load_artifact_defaults(root=tmp_path)
        assert warnings == []

    def test_strict_raises_on_missing_artifact_py(self, isolated_registries, tmp_path: Path):
        (tmp_path / "no_py_file").mkdir()

        from framework.artifacts.defaults import load_artifact_defaults

        with pytest.raises(ValueError, match="Missing ARTIFACT.py"):
            load_artifact_defaults(root=tmp_path, strict=True)

    def test_import_failure_logs_warning_default(self, isolated_registries, tmp_path: Path, monkeypatch):
        from framework.artifacts import defaults

        _write_artifact_py(tmp_path / "broken", "raise RuntimeError('boom')")
        warnings = _spy_on_logger_warnings(monkeypatch, defaults)

        defaults.load_artifact_defaults(root=tmp_path)
        assert any("Skipping invalid artifact" in m for m in warnings)

    def test_import_failure_raises_in_strict(self, isolated_registries, tmp_path: Path):
        _write_artifact_py(tmp_path / "broken", "raise RuntimeError('boom')")

        from framework.artifacts.defaults import load_artifact_defaults

        with pytest.raises(RuntimeError, match="boom"):
            load_artifact_defaults(root=tmp_path, strict=True)

    def test_rescan_is_idempotent(self, isolated_registries, tmp_path: Path):
        _write_artifact_py(
            tmp_path / "idempotent",
            '''
from framework.artifacts import artifact


@artifact(type="idempotent", label="Idempotent")
def summarize(content, _type):
    """stub"""
    return {}
''',
        )

        from framework.artifacts.defaults import _DEFAULTS, load_artifact_defaults

        first = load_artifact_defaults(root=tmp_path)
        first_count = sum(1 for d in first if d.name == "idempotent")
        second = load_artifact_defaults(root=tmp_path)
        second_count = sum(1 for d in second if d.name == "idempotent")

        assert first_count == 1
        assert second_count == 1
        assert "idempotent" in _DEFAULTS

    def test_folder_name_must_match_type_kwarg(self, isolated_registries, tmp_path: Path, monkeypatch):
        # Common bug: dev copies _template/, renames the folder, forgets to
        # update @artifact(type=...). The decorator registers under the
        # template's placeholder name while the folder says something else.
        # Default mode: warn loudly so it's noticed.
        from framework.artifacts import defaults

        _write_artifact_py(
            tmp_path / "renamed_folder",
            """
from framework.artifacts import artifact


@artifact(type="wrong_name", label="Mismatched")
def summarize(content, _type):
    return {}
""",
        )
        warnings = _spy_on_logger_warnings(monkeypatch, defaults)

        defaults.load_artifact_defaults(root=tmp_path)
        assert any("renamed_folder" in m for m in warnings), warnings

    def test_folder_name_mismatch_raises_in_strict(self, isolated_registries, tmp_path: Path):
        from framework.artifacts.defaults import load_artifact_defaults

        _write_artifact_py(
            tmp_path / "renamed_folder",
            """
from framework.artifacts import artifact


@artifact(type="wrong_name", label="Mismatched")
def summarize(content, _type):
    return {}
""",
        )

        with pytest.raises(ValueError, match="renamed_folder"):
            load_artifact_defaults(root=tmp_path, strict=True)

    def test_nonexistent_root_returns_list_without_raising(self, isolated_registries, tmp_path: Path):
        from framework.artifacts.defaults import load_artifact_defaults

        # Point at a dir that doesn't exist — walker should just skip and
        # return whatever's already in _DEFAULTS without raising.
        defaults = load_artifact_defaults(root=tmp_path / "does_not_exist")
        assert isinstance(defaults, list)
