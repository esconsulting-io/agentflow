"""Render resource catalogs shared by live and prospective prompts."""

from __future__ import annotations

from collections.abc import Sequence
from html import escape

from framework.artifacts import Artifact, is_llm_authored_artifact_type
from framework.knowledge_bases import KnowledgeBase
from framework.prompts.block_registry import PromptBlockEmpty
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
    "Before creating an artifact of a type whose spec is not already loaded in this conversation, call "
    'load_artifact_spec(name="<name>") with the exact catalog name; '
    "then follow the returned contract. This includes charts, tables and metrics, whether you emit a tag "
    "or call create_artifact, and whether their data comes from inline rows or a cached-result ref. "
    "A summary, search result or historical chart is data or a locator, not the authoring schema. "
    "When the user names a saved artifact type, match its <label> to the corresponding <name>, "
    "load that type's spec, and emit its required runtime data in that exact tag. "
    "A generic canvas generator cannot instantiate a saved artifact renderer. "
    "For revisions, use update_artifact when available after reading the complete saved content; "
    "pass its returned content_hash and wait for saved=true before claiming an edit. "
    "An artifact reference only presents existing content and cannot save changes. "
    "If the requested type is unavailable, explain that instead of substituting another type. "
    'Presenting an existing artifact with <artifact ref="art_..." /> needs no spec load because it creates '
    "no new content. Tool-produced types follow their producer tool's contract. "
    "Skills teach procedures and composition; load_artifact_spec supplies the selected artifact's exact schema."
)

_KNOWLEDGE_BASE_INSTRUCTION = (
    "Search relevant assigned KBs for information, data, policies, procedures, and documentation. "
    "Retry keyword search when evidence is incomplete. "
    "Ground claims and citations in returned evidence; state gaps. "
    "Label advice separately without implying the source prescribes it."
)

_KNOWLEDGE_BASE_CHUNK_CITATION = (
    'For <cite type="kb" ... />, copy id=citation_id, url=passage.source, '
    "file=documents[source].file_name, and chunk_index from the same returned chunk. "
    "Never mix identities across chunks or sources."
)

_KNOWLEDGE_BASE_DOCUMENT_ACCESS = (
    "Search the assigned KB with retrieval to obtain matching passages and source references. "
    "Pass a returned source unchanged to read_kb_document. "
    "Verify the requested file; a matching title does not prove originality. "
    "Copy its Citation unchanged into <cite> (type=kb_document; no id/chunk_index); never guess line ranges. "
    "Read further for missing facts; partial reads cannot prove absence."
)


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
                f"    <description>{escape(artifact.description)}</description>",
                "  </artifact>",
            )
        )
    lines.append("</available_artifacts>")
    return "\n".join(lines)


def render_knowledge_base_catalog(catalog: Sequence[KnowledgeBase], *, include_doc_access: bool) -> str:
    if not catalog:
        raise PromptBlockEmpty()
    lines = [
        f"  <instructions>{escape(_KNOWLEDGE_BASE_INSTRUCTION)}</instructions>",
        f"  <chunk_citations>{escape(_KNOWLEDGE_BASE_CHUNK_CITATION)}</chunk_citations>",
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
