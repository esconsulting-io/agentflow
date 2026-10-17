"""Canonical reviewable skill draft and upload parsing contracts."""

from __future__ import annotations

from pathlib import PurePosixPath

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictStr, field_validator

from framework.content_frontmatter import parse_frontmatter_text
from framework.content_layout import split_order_prefix
from framework.skills.frontmatter import SKILL_CONTENT_FIELDS, validate_skill_frontmatter
from framework.skills.validation import (
    MAX_DESCRIPTION_LENGTH,
    MAX_SKILL_BODY_LENGTH,
    MAX_SKILL_NAME_LENGTH,
    SKILL_NAME_PATTERN_TEXT,
    validate_skill_description,
    validate_skill_files,
    validate_skill_name,
    validate_skill_required_tools,
    validate_skill_tags,
)


class SkillDraftContent(BaseModel):
    """One canonical shape shared by upload previews and draft artifacts."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=MAX_SKILL_NAME_LENGTH, pattern=SKILL_NAME_PATTERN_TEXT)
    description: str = Field(min_length=1, max_length=MAX_DESCRIPTION_LENGTH)
    body: str = Field(default="", max_length=MAX_SKILL_BODY_LENGTH)
    tags: list[str] = Field(default_factory=list)
    required_tools: list[str] = Field(default_factory=list)
    files: dict[str, StrictStr] = Field(default_factory=dict)
    frontmatter: dict[str, JsonValue] = Field(default_factory=dict)

    @field_validator("frontmatter", mode="before")
    @classmethod
    def _validate_frontmatter(cls, value: object) -> dict[str, JsonValue]:
        return validate_skill_frontmatter(value)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        return validate_skill_name(value)

    @field_validator("required_tools")
    @classmethod
    def _validate_required_tools(cls, value: list[str]) -> list[str]:
        return validate_skill_required_tools(value)

    @field_validator("description")
    @classmethod
    def _validate_description(cls, value: str) -> str:
        return validate_skill_description(value)

    @field_validator("tags")
    @classmethod
    def _validate_tags(cls, value: list[str]) -> list[str]:
        return validate_skill_tags(value)

    @field_validator("files")
    @classmethod
    def _validate_files(cls, value: dict[str, str]) -> dict[str, str]:
        return validate_skill_files(value)


def _select_skill_markdown(files: dict[str, str]) -> str:
    skill_md_paths = [path for path in files if PurePosixPath(path).name == "SKILL.md"]
    if len(skill_md_paths) == 1:
        return skill_md_paths[0]
    if len(skill_md_paths) > 1:
        raise ValueError("Upload must contain exactly one SKILL.md")
    if len(files) == 1:
        only_path = next(iter(files))
        only_file = PurePosixPath(only_path)
        if only_file.parent == PurePosixPath(".") and only_file.suffix == ".md":
            return only_path
    raise ValueError("Upload a skill directory containing SKILL.md or one Markdown skill file")


def parse_skill_import(files: dict[str, str]) -> SkillDraftContent:
    """Parse selected upload files without writing catalog state."""
    skill_md_path = _select_skill_markdown(files)
    skill_path = PurePosixPath(skill_md_path)
    root = skill_path.parent

    if len(files) > 1:
        outside_root = [
            path for path in files if root != PurePosixPath(".") and not PurePosixPath(path).is_relative_to(root)
        ]
        if outside_root:
            raise ValueError("Every uploaded file must belong to the same skill directory")

    metadata, raw_body = parse_frontmatter_text(files[skill_md_path], source_name=skill_path.name)
    frontmatter = validate_skill_frontmatter(
        {key: value for key, value in metadata.items() if key not in SKILL_CONTENT_FIELDS}
    )

    has_frontmatter_name = "name" in metadata
    frontmatter_name = metadata.get("name")
    inferred_name: str | None = None
    if root != PurePosixPath("."):
        inferred_name, _ = split_order_prefix(root.name)
    elif skill_path.name != "SKILL.md":
        inferred_name = skill_path.stem

    if has_frontmatter_name and not isinstance(frontmatter_name, str):
        raise ValueError("Field 'name' must be a string")
    if has_frontmatter_name and inferred_name and frontmatter_name != inferred_name:
        raise ValueError(
            f"Uploaded skill name '{frontmatter_name}' must match its directory or filename '{inferred_name}'"
        )
    name = frontmatter_name if has_frontmatter_name else inferred_name
    if name is None:
        raise ValueError("A standalone SKILL.md upload must declare a frontmatter name")

    description = metadata.get("description")
    if not isinstance(description, str):
        raise ValueError("Field 'description' must be a string")
    tags = metadata.get("tags", [])
    support_files: dict[str, str] = {}
    for path, content in files.items():
        if path == skill_md_path:
            continue
        relative_path = str(PurePosixPath(path).relative_to(root)) if root != PurePosixPath(".") else path
        support_files[relative_path] = content

    return SkillDraftContent(
        name=name,
        description=description,
        body=raw_body.strip(),
        tags=tags,
        required_tools=validate_skill_required_tools(metadata.get("required_tools", [])),
        files=support_files,
        frontmatter=frontmatter,
    )


__all__ = ["SkillDraftContent", "parse_skill_import"]
