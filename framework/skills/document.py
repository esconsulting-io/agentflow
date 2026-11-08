"""The one parser for ``SKILL.md`` documents.

Disk discovery (``framework.skills.defaults``) and uploads
(``framework.skills.draft``) both turn ``SKILL.md`` text into a
``SkillDocument`` here, so a file produces the same skill however it arrives.
"""

from __future__ import annotations

import re
from typing import Annotated

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, JsonValue, ValidationError, model_validator

from framework.content_frontmatter import parse_frontmatter_text
from framework.content_layout import validate_agent_names
from framework.skills.validation import (
    SKILL_CONTENT_FIELDS,
    SkillDescription,
    SkillFrontmatter,
    SkillName,
    SkillRequiredArtifacts,
    SkillRequiredSkills,
    SkillRequiredTools,
    SkillTags,
    validate_skill_not_self_required,
)

# Directives that only bundled (on-disk) skills may declare: default agent grants and an environment gate.
SKILL_BUNDLE_DIRECTIVE_FIELDS = frozenset({"agents", "enabled_env"})
# Every frontmatter key the parser consumes; the rest is preserved as descriptive frontmatter.
SKILL_DOCUMENT_FIELDS = SKILL_CONTENT_FIELDS | SKILL_BUNDLE_DIRECTIVE_FIELDS
DESCRIPTIVE_FRONTMATTER_FIELDS = frozenset({"license", "compatibility", "metadata"})
_ENV_NAME_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]*$")


def ignored_skill_frontmatter_fields(frontmatter: dict[str, JsonValue]) -> list[str]:
    """Return preserved frontmatter keys that no AgentFlow behavior reads."""
    return sorted(set(frontmatter) - DESCRIPTIVE_FRONTMATTER_FIELDS)


def _validate_enabled_env(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("Field 'enabled_env' must be a non-empty string")
    if value != value.strip():
        raise ValueError("Field 'enabled_env' cannot contain surrounding whitespace")
    if not _ENV_NAME_PATTERN.match(value):
        raise ValueError(
            f"Field 'enabled_env' must be an uppercase environment variable name (matches {_ENV_NAME_PATTERN.pattern})"
        )
    return value


def _validate_default_agents(value: object) -> tuple[str, ...]:
    try:
        return tuple(validate_agent_names(value, field_name="agents"))
    except TypeError as exc:
        raise ValueError(str(exc)) from exc


class SkillDocument(BaseModel):
    """A parsed ``SKILL.md``. ``default_agents`` / ``enabled_env`` are ``None`` when not declared."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: SkillName
    description: SkillDescription
    body: str
    tags: SkillTags = Field(default_factory=list)
    required_tools: SkillRequiredTools = Field(default_factory=list)
    required_artifacts: SkillRequiredArtifacts = Field(default_factory=list)
    required_skills: SkillRequiredSkills = Field(default_factory=list)
    frontmatter: SkillFrontmatter
    default_agents: Annotated[tuple[str, ...] | None, BeforeValidator(_validate_default_agents)] = Field(
        default=None, alias="agents"
    )
    enabled_env: Annotated[str | None, BeforeValidator(_validate_enabled_env)] = None

    @model_validator(mode="after")
    def _reject_self_requirement(self) -> SkillDocument:
        validate_skill_not_self_required(self.name, self.required_skills)
        return self


def _declared_name(metadata: dict[str, object], inferred_name: str | None, *, source_name: str) -> str:
    if "name" not in metadata:
        if inferred_name is None:
            raise ValueError(f"{source_name} must declare a frontmatter name when no directory or file name sets one")
        return inferred_name
    declared = metadata["name"]
    if not isinstance(declared, str):
        raise ValueError("Field 'name' must be a string")
    if inferred_name is not None and declared != inferred_name:
        raise ValueError(f"Skill frontmatter name '{declared}' must match its directory or filename '{inferred_name}'")
    return declared


def _validation_error_messages(error: ValidationError) -> list[str]:
    """Render each Pydantic error as ``"<field>: <message>"``, keeping a validator's own message verbatim."""
    messages: list[str] = []
    for detail in error.errors():
        field = ".".join(str(part) for part in detail["loc"])
        cause = detail.get("ctx", {}).get("error")
        message = str(cause) if detail["type"] == "value_error" and cause is not None else detail["msg"]
        messages.append(f"{field}: {message}")
    return messages


def parse_skill_document(text: str, *, source_name: str, inferred_name: str | None) -> SkillDocument:
    """Parse ``SKILL.md`` text into a validated ``SkillDocument``.

    ``inferred_name`` is the name the location implies (skill folder or upload
    filename); a frontmatter ``name`` must match it, and is required when there
    is none. Every field is validated once and every problem is reported in a
    single ``ValueError``. Absent list fields default to empty; keys outside
    ``SKILL_DOCUMENT_FIELDS`` are kept as descriptive frontmatter.
    """
    metadata, raw_body = parse_frontmatter_text(text, source_name=source_name)
    fields: dict[str, object] = {key: metadata[key] for key in SKILL_DOCUMENT_FIELDS - {"name"} if key in metadata}
    fields["body"] = raw_body.strip()
    fields["frontmatter"] = {key: value for key, value in metadata.items() if key not in SKILL_DOCUMENT_FIELDS}
    name_error: str | None = None
    try:
        fields["name"] = _declared_name(metadata, inferred_name, source_name=source_name)
    except ValueError as exc:
        name_error = str(exc)
    try:
        document = SkillDocument.model_validate(fields)
    except ValidationError as exc:
        messages = _validation_error_messages(exc)
        if name_error is not None:
            # The name error explains why ``name`` is absent, so Pydantic's "name: Field required" is dropped.
            messages = [name_error, *(message for message in messages if not message.startswith("name: "))]
        raise ValueError("; ".join(messages)) from exc
    if name_error is not None:
        raise ValueError(name_error)
    return document
