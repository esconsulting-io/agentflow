"""Render resource catalogs shared by live and prospective prompts."""

from __future__ import annotations

from collections.abc import Sequence
from html import escape

from framework.artifacts import Artifact, is_llm_authored_artifact_type
from framework.knowledge_bases import KnowledgeBase
from framework.prompts.block_registry import PromptBlockEmpty, wrap_prompt_block
from framework.skills import Skill

_SKILL_INSTRUCTION = (
    "The following skills provide specialized instructions for specific tasks. "
    "When a task matches a skill's description, call load_skill with that skill's exact <name> "
    "to load its full instructions. "
    "Use only names listed below; do not invent names from the agent title, account names, "
    "topics, or tools. If nothing matches, skip load_skill and continue with tools or knowledge bases."
)

_ARTIFACT_INSTRUCTION = (
    "These are the artifact types you can emit; each entry is a one-line summary. "
    "Before emitting any authored-XML type for the first time in a conversation, you MUST call "
    'load_artifact_spec(artifact_type="<name>") with the exact catalog name; '
    "never infer its tag body from the summary. "
    "These authored-XML types (drafts, report, tables, canvases, magazine) have exact contracts "
    "and malformed tags are rejected. "
    "Types you surface with a self-closing ref tag after a tool returns a cache_id, and tool-driven "
    "types, need no spec load — their summary plus your cached-results instructions already cover them; "
    "still call load_artifact_spec if you are genuinely unsure of a tag's schema."
)


def render_skill_catalog(skills: Sequence[Skill]) -> str:
    lines = ["  <instructions>", f"    {escape(_SKILL_INSTRUCTION)}", "  </instructions>"]
    for skill in skills:
        lines.extend(
            (
                "",
                "  <skill>",
                f"    <name>{escape(skill.name)}</name>",
                f"    <description>{escape(skill.description)}</description>",
                "  </skill>",
            )
        )
    return wrap_prompt_block("available_skills", "\n".join(lines))


def render_artifact_catalog(artifacts: Sequence[Artifact]) -> str:
    visible = [artifact for artifact in artifacts if is_llm_authored_artifact_type(artifact.name)]
    if not visible:
        raise PromptBlockEmpty()
    lines = ["  <instructions>", f"    {escape(_ARTIFACT_INSTRUCTION)}", "  </instructions>"]
    for artifact in visible:
        lines.extend(
            (
                "",
                "  <artifact>",
                f"    <name>{escape(artifact.name)}</name>",
                f"    <description>{escape(artifact.description)}</description>",
                "  </artifact>",
            )
        )
    return wrap_prompt_block("available_artifacts", "\n".join(lines))


def render_knowledge_base_catalog(catalog: Sequence[KnowledgeBase], *, include_doc_access: bool) -> str:
    lines: list[str] = []
    for knowledge_base in catalog:
        if lines:
            lines.append("")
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
        lines.extend(
            (
                "",
                "  <knowledge_base_full_doc_access>",
                "    Each chunk returned by `retrieval` includes a percent-encoded `source` field like "
                "`kb://&lt;kb_id&gt;/&lt;document_id&gt;`. To fetch the FULL source document for a chunk "
                "that lacks context, call `read_kb_document` with that `source` verbatim.",
                "  </knowledge_base_full_doc_access>",
            )
        )
    return "\n".join(lines)
