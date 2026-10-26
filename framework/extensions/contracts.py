"""Public contract for an install-time AgentFlow extension."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
import re

EXTENSION_API_VERSION = 1
EXTENSION_EXPORT_NAME = "extension"
SUPPORTED_EXTENSION_CONTENT_SUBDIRS = (
    "prompts",
    "artifacts",
    "skills",
    "knowledge_bases",
    "mentions",
    "entity_resolvers",
    "context/resolvers",
)

_EXTENSION_ID_RE = re.compile(r"^[a-z][a-z0-9-]*$")
_VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?$")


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
class AgentFlowExtension:
    """One explicitly configured unit of customer code and content.

    ``register`` composes code-backed capabilities through AgentFlow's existing
    decorators and registries. ``content_root`` contributes prompts, artifacts,
    skills, knowledge bases, mentions, and entity resolvers through the existing
    content discovery pipeline. ``migrations`` contributes only packaged revision
    files; AgentFlow owns their environment and execution.
    ``tenant_chat_settings`` opts the installation into shared chat preferences;
    the default preserves user-owned preferences.
    """

    id: str
    version: str
    register: Callable[[], None] | None = None
    content_root: Path | None = None
    api_version: int = EXTENSION_API_VERSION
    migrations: ExtensionMigrationSet | None = None
    tenant_chat_settings: bool = False

    def __post_init__(self) -> None:
        if type(self.tenant_chat_settings) is not bool:
            raise InvalidExtensionError("extension tenant_chat_settings must be a boolean")
        if not isinstance(self.id, str) or not _EXTENSION_ID_RE.fullmatch(self.id):
            raise InvalidExtensionError("extension id must be lowercase kebab-case")
        if not isinstance(self.version, str) or not _VERSION_RE.fullmatch(self.version):
            raise InvalidExtensionError("extension version must be a semantic version such as 1.2.3")
        if not isinstance(self.api_version, int) or isinstance(self.api_version, bool):
            raise InvalidExtensionError("extension api_version must be an integer")
        if self.register is not None and not callable(self.register):
            raise InvalidExtensionError("extension register must be callable")
        if self.content_root is not None and not isinstance(self.content_root, Path):
            raise InvalidExtensionError("extension content_root must be a pathlib.Path")
        if self.migrations is not None and not isinstance(self.migrations, ExtensionMigrationSet):
            raise InvalidExtensionError("extension migrations must be an ExtensionMigrationSet")
        if self.register is None and self.content_root is None and self.migrations is None:
            raise InvalidExtensionError("extension must define register, content_root, migrations, or a combination")


__all__ = [
    "EXTENSION_API_VERSION",
    "EXTENSION_EXPORT_NAME",
    "SUPPORTED_EXTENSION_CONTENT_SUBDIRS",
    "AgentFlowExtension",
    "ExtensionMigrationSet",
    "InvalidExtensionError",
]
