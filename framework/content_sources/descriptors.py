"""Public contract for an install-time AgentFlow extension."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
import re
from typing import Any

from packaging.specifiers import InvalidSpecifier, SpecifierSet

from framework.content_sources import SUPPORTED_CONTENT_SUBDIRS
from framework.utils.validation import KEBAB_OR_SNAKE_NAME_RE, is_exact_str

EXTENSION_API_VERSION = 2
EXTENSION_EXPORT_NAME = "extension"
SUPPORTED_EXTENSION_CONTENT_SUBDIRS = (*SUPPORTED_CONTENT_SUBDIRS, "eval_question_sets")

_KEBAB_NAME_RE = re.compile(r"[a-z][a-z0-9-]*")
_VERSION_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?")


class InvalidExtensionError(ValueError):
    """Raised when an extension descriptor violates the public contract."""


@dataclass(frozen=True, slots=True)
class ExtensionMigrationSet:
    """Packaged Alembic revisions owned by one extension.

    AgentFlow owns the Alembic environment and runner. Extensions contribute
    only a versions directory so they cannot replace deployment orchestration
    or migration connection handling.
    """

    versions_root: Path

    def __post_init__(self) -> None:
        if not isinstance(self.versions_root, Path):
            raise InvalidExtensionError("extension migrations versions_root must be a pathlib.Path")


@dataclass(frozen=True, slots=True)
class EvaluationQuestionSetContribution:
    """Read-only question and expected-answer data shipped by one extension."""

    id: str
    name: str
    scenario_file: Path
    eval_environment: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not KEBAB_OR_SNAKE_NAME_RE.fullmatch(self.id):
            raise InvalidExtensionError(
                "evaluation question-set id must be a lowercase identifier using underscores or dashes"
            )
        if not is_exact_str(self.name):
            raise InvalidExtensionError("evaluation question-set name must be a non-empty exact string")
        if not isinstance(self.scenario_file, Path) or not self.scenario_file.is_absolute():
            raise InvalidExtensionError("evaluation question-set scenario_file must be an absolute path")
        if self.eval_environment is not None and (
            not isinstance(self.eval_environment, str) or not KEBAB_OR_SNAKE_NAME_RE.fullmatch(self.eval_environment)
        ):
            raise InvalidExtensionError("evaluation question-set eval_environment must be a lowercase identifier")


@dataclass(frozen=True, slots=True)
class AgentFlowExtension:
    """One explicitly configured unit of customer code and content.

    Either ``setup(af)`` or ``register()`` composes code-backed capabilities through AgentFlow's existing
    decorators and registries. ``content_root`` contributes prompts, artifacts,
    skills, knowledge bases, mentions, and entity resolvers through the existing
    content discovery pipeline. ``migrations`` contributes only packaged revision
    files; AgentFlow owns their environment and execution.
    ``evaluation_question_sets`` contributes read-only evaluation scenarios whose
    files live under ``content_root/eval_question_sets``.
    ``tenant_chat_settings`` opts the installation into shared chat preferences;
    the default preserves user-owned preferences.
    ``requires_core`` is an advisory PEP 440 version range for agentflow-backend.
    """

    id: str
    version: str
    register: Callable[[], None] | None = None
    content_root: Path | None = None
    # Unversioned installed descriptors were authored against v1, regardless of the host release.
    api_version: int = EXTENSION_API_VERSION
    migrations: ExtensionMigrationSet | None = None
    tenant_chat_settings: bool = False
    evaluation_question_sets: tuple[EvaluationQuestionSetContribution, ...] = ()
    internal_proxy_available: Callable[[], bool] | None = None
    requires_core: str | None = None
    # Descriptor discovery is independent of the host's registration API.
    setup: Callable[[Any], None] | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        if self.requires_core is not None:
            if not is_exact_str(self.requires_core):
                raise InvalidExtensionError("requires_core must be a non-empty exact string")
            try:
                if not SpecifierSet(self.requires_core):
                    raise InvalidSpecifier
            except InvalidSpecifier as exc:
                raise InvalidExtensionError("requires_core must be a PEP 440 version specifier") from exc
        if type(self.tenant_chat_settings) is not bool:
            raise InvalidExtensionError("extension tenant_chat_settings must be a boolean")
        if not isinstance(self.id, str) or not _KEBAB_NAME_RE.fullmatch(self.id):
            raise InvalidExtensionError("extension id must be lowercase kebab-case")
        if not isinstance(self.version, str) or not _VERSION_RE.fullmatch(self.version):
            raise InvalidExtensionError("extension version must be a semantic version such as 1.2.3")
        if not isinstance(self.api_version, int) or isinstance(self.api_version, bool):
            raise InvalidExtensionError("extension api_version must be an integer")
        if self.internal_proxy_available is not None and not callable(self.internal_proxy_available):
            raise InvalidExtensionError("internal_proxy_available must be callable")
        if self.register is not None and self.setup is not None:
            raise InvalidExtensionError(
                f"extension {self.id!r} cannot define both register and setup."
                " Supply either register=register or setup=setup."
            )
        if self.setup is not None and not callable(self.setup):
            raise InvalidExtensionError("extension setup must be callable")
        if self.register is not None and not callable(self.register):
            raise InvalidExtensionError("extension register must be callable")
        if self.content_root is not None and not isinstance(self.content_root, Path):
            raise InvalidExtensionError("extension content_root must be a pathlib.Path")
        if self.migrations is not None and not isinstance(self.migrations, ExtensionMigrationSet):
            raise InvalidExtensionError("extension migrations must be an ExtensionMigrationSet")
        if not isinstance(self.evaluation_question_sets, tuple) or any(
            not isinstance(question_set, EvaluationQuestionSetContribution)
            for question_set in self.evaluation_question_sets
        ):
            raise InvalidExtensionError("extension evaluation_question_sets must be a tuple of contributions")
        question_set_ids = [question_set.id for question_set in self.evaluation_question_sets]
        if len(question_set_ids) != len(set(question_set_ids)):
            raise InvalidExtensionError("extension evaluation question-set ids must be unique")
        if self.evaluation_question_sets and self.content_root is None:
            raise InvalidExtensionError("extension evaluation question sets require a content_root")
        if (
            self.register is None
            and self.setup is None
            and self.content_root is None
            and self.migrations is None
            and self.internal_proxy_available is None
        ):
            raise InvalidExtensionError(
                "extension must define setup, register, content_root, migrations, or internal_proxy_available"
            )
