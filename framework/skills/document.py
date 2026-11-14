"""The one parser for ``SKILL.md`` documents.

Disk discovery (``framework.skills.defaults``) and uploads
(``framework.skills.draft``) both turn ``SKILL.md`` text into a
``SkillDocument`` here, so a file produces the same skill however it arrives.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    JsonValue,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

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

# Directives that only bundled (on-disk) skills may declare: default agent grants.
SKILL_BUNDLE_DIRECTIVE_FIELDS = frozenset({"agents"})
# Every frontmatter key the parser consumes; the rest is preserved as descriptive frontmatter.
SKILL_DOCUMENT_FIELDS = SKILL_CONTENT_FIELDS | SKILL_BUNDLE_DIRECTIVE_FIELDS
DESCRIPTIVE_FRONTMATTER_FIELDS = frozenset({"license", "compatibility", "metadata"})


def ignored_skill_frontmatter_fields(frontmatter: dict[str, JsonValue]) -> list[str]:
    """Return preserved frontmatter keys that no AgentFlow behavior reads."""
    return sorted(set(frontmatter) - DESCRIPTIVE_FRONTMATTER_FIELDS)


@dataclass(frozen=True, slots=True)
class _SkillDocumentSource:
    """Where a ``SKILL.md`` came from: the validation context that resolves its name.

    ``inferred_name`` is the name the location implies (skill folder or upload
    filename), or ``None`` when the location implies none.
    """

    source_name: str
    inferred_name: str | None
    declares_name: bool


class SkillDocument(BaseModel):
    """A parsed ``SKILL.md``. ``default_agents`` is ``None`` when not declared.

    Validate with a ``_SkillDocumentSource`` context: a declared frontmatter
    ``name`` must match the inferred name, and the inferred name is used when
    none is declared.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: SkillName
    description: SkillDescription
    body: str
    tags: SkillTags = Field(default_factory=list)
    required_tools: SkillRequiredTools = Field(default_factory=list)
    required_artifacts: SkillRequiredArtifacts = Field(default_factory=list)
    required_skills: SkillRequiredSkills = Field(default_factory=list)
    frontmatter: SkillFrontmatter
    default_agents: Annotated[tuple[str, ...] | None, BeforeValidator(validate_agent_names)] = Field(
        default=None, alias="agents"
    )

    @field_validator("name", mode="before")
    @classmethod
    def _resolve_name(cls, declared: object, info: ValidationInfo) -> object:
        source = info.context
        if not isinstance(source, _SkillDocumentSource):
            raise RuntimeError("SkillDocument is validated only with a _SkillDocumentSource context")
        if not source.declares_name:
            if source.inferred_name is None:
                raise ValueError(
                    f"{source.source_name} must declare a frontmatter name when no directory or file name sets one"
                )
            return source.inferred_name
        if not isinstance(declared, str):
            raise ValueError("Field 'name' must be a string")
        if source.inferred_name is not None and declared != source.inferred_name:
            raise ValueError(
                f"Skill frontmatter name '{declared}' must match its directory or filename '{source.inferred_name}'"
            )
        return declared

    @model_validator(mode="after")
    def _reject_self_requirement(self) -> SkillDocument:
        validate_skill_not_self_required(self.name, self.required_skills)
        return self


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
    fields["name"] = metadata.get("name")
    fields["body"] = raw_body.strip()
    fields["frontmatter"] = {key: value for key, value in metadata.items() if key not in SKILL_DOCUMENT_FIELDS}
    source = _SkillDocumentSource(
        source_name=source_name, inferred_name=inferred_name, declares_name="name" in metadata
    )
    try:
        return SkillDocument.model_validate(fields, context=source)
    except ValidationError as exc:
        raise ValueError("; ".join(_validation_error_messages(exc))) from exc
