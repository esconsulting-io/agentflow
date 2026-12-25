"""Render resource catalogs shared by live and prospective prompts."""

from __future__ import annotations

from collections.abc import Sequence
from html import escape

from agentflow_core.artifacts import Artifact, is_llm_authored_artifact_type
from agentflow_core.content_paths import builtin_prompt_root
from agentflow_core.knowledge.catalog import KnowledgeBaseCatalogEntry
from agentflow_core.prompts.errors import PromptBlockEmpty
from agentflow_core.skills import Skill


def _guidance(block: str, filename: str) -> str:
    # allow[SEC-6/unsanitised-path-join:code-owned-name]: every caller passes a literal bundled file name
    return (builtin_prompt_root() / "dynamic" / block / filename).read_text(encoding="utf-8").strip()


_SKILL_INSTRUCTION = _guidance("available_skills", "instructions.md")

_ARTIFACT_INSTRUCTION = _guidance("available_artifacts", "instructions.md")

_KNOWLEDGE_BASE_INSTRUCTION = _guidance("available_knowledge_bases", "instructions.md")

_KNOWLEDGE_BASE_DOCUMENT_ACCESS = _guidance("available_knowledge_bases", "document_access.md")


def render_skill_catalog(skills: Sequence[Skill]) -> str:
    lines = ["<available_skills>", f"  <instructions>{escape(_SKILL_INSTRUCTION)}</instructions>"]
    for skill in skills:
        lines.extend(
            (
                "  <skill>",
                f"    <name>{escape(skill.name)}</name>",
                f"    <description>{escape(skill.description)}</description>",
                "  </skill>",
            )
        )
    lines.append("</available_skills>")
    return "\n".join(lines)


def render_artifact_catalog(artifacts: Sequence[Artifact]) -> str:
    visible = [artifact for artifact in artifacts if is_llm_authored_artifact_type(artifact.name)]
    if not visible:
        raise PromptBlockEmpty()
    lines = ["<available_artifacts>", f"  <instructions>{escape(_ARTIFACT_INSTRUCTION)}</instructions>"]
    for artifact in visible:
        lines.extend(
            (
                "  <artifact>",
                f"    <name>{escape(artifact.name)}</name>",
                f"    <label>{escape(artifact.label)}</label>",
                f"    <display_mode>{escape(artifact.display_mode)}</display_mode>",
                f"    <description>{escape(artifact.description)}</description>",
                "  </artifact>",
            )
        )
    lines.append("</available_artifacts>")
    return "\n".join(lines)


def render_knowledge_base_catalog(catalog: Sequence[KnowledgeBaseCatalogEntry], *, include_doc_access: bool) -> str:
    if not catalog:
        raise PromptBlockEmpty()
    lines = [
        f"  <instructions>{escape(_KNOWLEDGE_BASE_INSTRUCTION)}</instructions>",
    ]
    for knowledge_base in catalog:
        lines.extend(
            (
                "  <knowledge_base>",
                f"    <id>{escape(knowledge_base.id)}</id>",
                f"    <name>{escape(knowledge_base.name)}</name>",
            )
        )
        if knowledge_base.description:
            lines.append(f"    <description>{escape(knowledge_base.description)}</description>")
        lines.append("  </knowledge_base>")
    if include_doc_access:
        lines.append(
            "<knowledge_base_full_doc_access>"
            f"{escape(_KNOWLEDGE_BASE_DOCUMENT_ACCESS)}"
            "</knowledge_base_full_doc_access>"
        )
    return "\n".join(lines)
