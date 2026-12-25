from __future__ import annotations

from pydantic import ValidationError
import pytest

from agentflow_core.skills.draft import SkillDraftContent, parse_skill_import


def test_parse_skill_directory_preserves_nested_support_files() -> None:
    draft = parse_skill_import(
        {
            "customer-brief/SKILL.md": (
                "---\ndescription: Build customer briefs from grounded account context.\n"
                "tags: [customers, writing]\n---\n# Workflow\n\nUse the supplied account facts.\n"
            ),
            "customer-brief/references/schema.md": "# Account schema\n",
            "customer-brief/scripts/format.py": "print('format')\n",
        }
    )

    assert draft == SkillDraftContent(
        name="customer-brief",
        description="Build customer briefs from grounded account context.",
        body="# Workflow\n\nUse the supplied account facts.",
        tags=["customers", "writing"],
        files={
            "references/schema.md": "# Account schema\n",
            "scripts/format.py": "print('format')\n",
        },
    )


def test_parse_skill_directory_excludes_its_order_prefix_from_the_name() -> None:
    draft = parse_skill_import(
        {
            "10-customer-brief/SKILL.md": (
                "---\ndescription: Build customer briefs.\n---\nUse the supplied account facts."
            )
        }
    )

    assert draft.name == "customer-brief"


def test_parse_named_markdown_file_uses_filename_as_name() -> None:
    draft = parse_skill_import(
        {
            "meeting-recap.md": (
                "---\ndescription: Turn meeting notes into concise recaps.\ntags: [meetings]\n---\nSummarize decisions."
            )
        }
    )

    assert draft.name == "meeting-recap"
    assert draft.description == "Turn meeting notes into concise recaps."
    assert draft.body == "Summarize decisions."


def test_parse_skill_import_treats_only_delimiter_lines_as_frontmatter_boundaries() -> None:
    draft = parse_skill_import(
        {
            "comparison.md": (
                '---\ndescription: "Compare A---B without corrupting frontmatter."\n---\nUse an exact comparison.'
            )
        }
    )

    assert draft.description == "Compare A---B without corrupting frontmatter."
    assert draft.body == "Use an exact comparison."


def test_parse_standalone_skill_md_accepts_explicit_frontmatter_name() -> None:
    draft = parse_skill_import(
        {
            "SKILL.md": (
                "---\nname: account-research\n"
                "description: Research accounts with cited sources.\n"
                "---\nResearch carefully."
            )
        }
    )

    assert draft.name == "account-research"


@pytest.mark.parametrize(
    ("files", "message"),
    [
        ({"notes.txt": "not markdown"}, "directory containing SKILL.md"),
        (
            {
                "one/SKILL.md": "---\ndescription: One.\n---\nBody",
                "two/SKILL.md": "---\ndescription: Two.\n---\nBody",
            },
            "exactly one SKILL.md",
        ),
        (
            {"wrong-name/SKILL.md": ("---\nname: another-name\ndescription: A valid description.\n---\nBody")},
            "must match its directory",
        ),
        (
            {"named-skill.md": "---\nname: ''\ndescription: A valid description.\n---\nBody"},
            "must match its directory or filename",
        ),
        (
            {"named-skill.md": "---\nname: null\ndescription: A valid description.\n---\nBody"},
            "Field 'name' must be a string",
        ),
        (
            {"broken.md": "---\n[]\n---\nBody"},
            "frontmatter must be a YAML mapping",
        ),
        (
            {"broken.md": "---\ndescription: Valid.\ntags: null\n---\nBody"},
            "tags: Input should be a valid list",
        ),
    ],
)
def test_parse_skill_import_rejects_ambiguous_or_unsupported_uploads(
    files: dict[str, str],
    message: str,
) -> None:
    with pytest.raises((ValueError, ValidationError), match=message):
        parse_skill_import(files)


def test_skill_draft_reuses_exact_tag_and_file_contracts() -> None:
    with pytest.raises(ValidationError, match="single hyphens"):
        SkillDraftContent(
            name="valid-name",
            description="Valid description.",
            tags=["Not Valid"],
            files={},
        )

    with pytest.raises(ValidationError, match="SKILL.md, which is the skill body"):
        SkillDraftContent(
            name="valid-name",
            description="Valid description.",
            tags=[],
            files={"references/SKILL.md": "nested duplicate"},
        )


@pytest.mark.parametrize(
    "field",
    [
        "license: 12",
        "compatibility: null",
        "compatibility: " + "x" * 501,
        "metadata: {version: 1}",
        "metadata: [author]",
    ],
)
def test_import_rejects_malformed_supported_metadata(field: str) -> None:
    with pytest.raises(ValueError):
        parse_skill_import({"portable.md": f"---\ndescription: Portable workflow.\n{field}\n---\nBody"})


def test_import_preserves_standard_and_vendor_metadata_without_granting_tools() -> None:
    draft = parse_skill_import(
        {
            "portable/SKILL.md": """---
name: portable
description: Portable workflow.
license: MIT
compatibility: Requires git
metadata: {author: example, version: "1"}
required_tools: [load_skill]
allowed-tools: Bash(git:*) Read
argument-hint: "[query]"
argument-hints: [query, format]
vendor-options: {enabled: true, limit: 2, nested: [null, value]}
---
Instructions only.
""",
        }
    )
    assert draft.frontmatter == {
        "license": "MIT",
        "compatibility": "Requires git",
        "metadata": {"author": "example", "version": "1"},
        "allowed-tools": "Bash(git:*) Read",
        "argument-hint": "[query]",
        "argument-hints": ["query", "format"],
        "vendor-options": {"enabled": True, "limit": 2, "nested": [None, "value"]},
    }
    assert draft.required_tools == ["load_skill"]
    assert draft.body == "Instructions only."


def test_skill_frontmatter_cannot_override_owned_fields_or_coerce_values() -> None:
    for frontmatter in ({"required_tools": ["Read"]}, {"metadata": {"version": 1}}, {"license": None}):
        with pytest.raises(ValidationError):
            SkillDraftContent(name="portable", description="Portable workflow.", frontmatter=frontmatter)


@pytest.mark.parametrize(
    ("path", "name"),
    [
        ("meeting-recap.md", "meeting-recap"),
        ("Meeting Notes (Final).md", "meeting-notes-final"),
        ("SKILL.md", "skill"),
        ("Runbook.MD", "runbook"),
        ("客户指南.md", "skill"),
        ("x" * 100 + ".md", "x" * 64),
        ("my-notes/notes.md", "my-notes"),
    ],
)
def test_plain_markdown_upload_produces_a_saveable_draft(path: str, name: str) -> None:
    """Uploading ordinary Markdown must reach the editable preview without metadata authoring."""
    draft = parse_skill_import({path: "\ufeff\n# Meeting recap\n\nKeep **all** decisions.\n"})
    assert draft == SkillDraftContent(
        name=name,
        description="Meeting recap",
        body="# Meeting recap\n\nKeep **all** decisions.",
    )


@pytest.mark.parametrize(
    ("text", "description", "body"),
    [
        ("", "notes.md", ""),
        ("  \n", "notes.md", "  "),
        ("---\n---\nInstructions.", "Instructions.", "Instructions."),
        ("---\n# Workflow\nUse facts.", "Workflow", "---\n# Workflow\nUse facts."),
        ("---\ntags: [writing]\n---\nUse facts.", "Use facts.", "Use facts."),
        ("---\n# Steps\n---\nBody", "Steps", "---\n# Steps\n---\nBody"),
        ("    code()", "code()", "    code()"),
        ("a" * 1100, "a" * 1024, "a" * 1100),
    ],
)
def test_missing_metadata_uses_bounded_defaults_without_losing_body(text: str, description: str, body: str) -> None:
    draft = parse_skill_import({"notes.md": text})
    assert (draft.name, draft.description, draft.body) == ("notes", description, body)
    assert draft.tags == (["writing"] if "tags:" in text else [])


def test_plain_skill_directory_keeps_support_files() -> None:
    draft = parse_skill_import(
        {"10-Research Notes/SKILL.md": "Research with citations.", "10-Research Notes/ref.md": "Source facts."}
    )
    assert draft == SkillDraftContent(
        name="research-notes",
        description="Research with citations.",
        body="Research with citations.",
        files={"ref.md": "Source facts."},
    )
