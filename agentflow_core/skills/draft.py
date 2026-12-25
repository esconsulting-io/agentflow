"""Canonical reviewable skill draft and upload parsing contracts."""

from __future__ import annotations

from pathlib import PurePosixPath
import re

from pydantic import BaseModel, ConfigDict, Field, model_validator

from agentflow_core.content_layout import split_order_prefix
from agentflow_core.skills.document import parse_skill_document
from agentflow_core.skills.validation import (
    MAX_SKILL_BODY_LENGTH,
    MAX_SKILL_NAME_LENGTH,
    SkillDescription,
    SkillFiles,
    SkillFrontmatter,
    SkillName,
    SkillRequiredArtifacts,
    SkillRequiredSkills,
    SkillRequiredTools,
    SkillTags,
    validate_skill_not_self_required,
)


class SkillDraftContent(BaseModel):
    """One canonical shape shared by upload previews, skill creation, and draft artifacts."""

    model_config = ConfigDict(extra="forbid")

    name: SkillName
    description: SkillDescription
    body: str = Field(default="", max_length=MAX_SKILL_BODY_LENGTH)
    tags: SkillTags = Field(default_factory=list)
    required_tools: SkillRequiredTools = Field(default_factory=list)
    required_artifacts: SkillRequiredArtifacts = Field(default_factory=list)
    required_skills: SkillRequiredSkills = Field(default_factory=list)
    files: SkillFiles = Field(default_factory=dict)
    frontmatter: SkillFrontmatter = Field(default_factory=dict)

    @model_validator(mode="after")
    def _reject_self_requirement(self) -> SkillDraftContent:
        validate_skill_not_self_required(self.name, self.required_skills)
        return self


def _select_skill_markdown(files: dict[str, str]) -> str:
    skill_md_paths = [path for path in files if PurePosixPath(path).name == "SKILL.md"]
    if len(skill_md_paths) == 1:
        return skill_md_paths[0]
    if len(skill_md_paths) > 1:
        raise ValueError("Upload must contain exactly one SKILL.md")
    if len(files) == 1:
        only_path = next(iter(files))
        only_file = PurePosixPath(only_path)
        if only_file.suffix.lower() == ".md":
            return only_path
    raise ValueError("Upload a skill directory containing SKILL.md or one Markdown skill file")


def parse_skill_import(files: dict[str, str]) -> SkillDraftContent:
    """Parse selected upload files without writing catalog state.

    The bundle-only ``agents`` directive is rejected: it configures skills
    shipped on disk and has no meaning for a tenant upload.
    """
    skill_md_path = _select_skill_markdown(files)
    skill_path = PurePosixPath(skill_md_path)
    root = skill_path.parent
    is_directory_upload = root != PurePosixPath(".")

    if is_directory_upload and any(not PurePosixPath(path).is_relative_to(root) for path in files):
        raise ValueError("Every uploaded file must belong to the same skill directory")

    if is_directory_upload:
        inferred_name: str | None = split_order_prefix(root.name)[0]
    elif skill_path.name != "SKILL.md":
        inferred_name = skill_path.stem
    else:
        inferred_name = None
    if inferred_name is not None:
        inferred_name = re.sub(r"[^a-z0-9]+", "-", inferred_name.lower()).strip("-")
        inferred_name = inferred_name[:MAX_SKILL_NAME_LENGTH].rstrip("-") or "skill"
    document = parse_skill_document(
        files[skill_md_path], source_name=skill_path.name, inferred_name=inferred_name, upload=True
    )
    if document.default_agents is not None:
        raise ValueError("Frontmatter field 'agents' is only valid for bundled skills; remove it before uploading")

    support_files = {
        str(PurePosixPath(path).relative_to(root)) if is_directory_upload else path: content
        for path, content in files.items()
        if path != skill_md_path
    }
    return SkillDraftContent(
        name=document.name,
        description=document.description,
        body=document.body,
        tags=list(document.tags),
        required_tools=list(document.required_tools),
        required_artifacts=list(document.required_artifacts),
        required_skills=list(document.required_skills),
        files=support_files,
        frontmatter=document.frontmatter,
    )
