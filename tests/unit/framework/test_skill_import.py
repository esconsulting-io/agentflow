from __future__ import annotations

from pydantic import ValidationError
import pytest

from framework.skills.draft import SkillDraftContent, parse_skill_import

pytestmark = [pytest.mark.unit, pytest.mark.fast]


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
            {"lowercase/skill.md": "---\ndescription: Lowercase file.\n---\nBody"},
            "directory containing SKILL.md",
        ),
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
            {"skill/SKILL.md": "---\ndescription: Valid.\nagents: [MainAgent]\n---\nBody"},
            "Unsupported uploaded frontmatter fields",
        ),
        (
            {"broken.md": "---\n[]\n---\nBody"},
            "frontmatter must be a YAML mapping",
        ),
        (
            {"broken.md": "---\n---\nBody"},
            "frontmatter must be a YAML mapping",
        ),
        (
            {"broken.md": "---\ndescription: Valid.\ntags: null\n---\nBody"},
            "valid list",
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

    with pytest.raises(ValidationError, match="relative POSIX"):
        SkillDraftContent(
            name="valid-name",
            description="Valid description.",
            tags=[],
            files={"references/SKILL.md": "nested duplicate"},
        )
