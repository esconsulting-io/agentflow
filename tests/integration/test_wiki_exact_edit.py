"""The native Wiki owner enforces exact matching and conditional saves together."""

import asyncio
from uuid import uuid4

import pytest

from agentflow_core.execution.runtime_partition import PersonalScopePartition
from agentflow_core.wiki import WikiPageConflict, edit_wiki_page, get_wiki_page, upsert_wiki_page

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.usefixtures("processing_tenant")]

_LEGACY = PersonalScopePartition(None)


async def test_native_exact_edit_preserves_surroundings_and_rejects_a_competing_writer():
    owner = f"wiki-edit-{uuid4().hex}"
    content = "## Staging\n  Run checks.\n## Production\n  Run checks.\n東京 — 09:00\n"
    original = await upsert_wiki_page(owner, "runbook.md", content, partition=_LEGACY)
    with pytest.raises(ValueError, match="was found 2 times"):
        await edit_wiki_page(
            owner,
            original.path,
            "Run checks.",
            "Record checks.",
            expected_updated_at=original.updated_at,
            partition=_LEGACY,
        )
    assert (await get_wiki_page(owner, original.path, partition=_LEGACY)).content == content

    async def edit(new_text):
        return await edit_wiki_page(
            owner, original.path, "東京 — 09:00", new_text, expected_updated_at=original.updated_at, partition=_LEGACY
        )

    outcomes = await asyncio.gather(edit("東京 — 10:00"), edit("東京 — 11:00"), return_exceptions=True)
    saved = [result[0] for result in outcomes if not isinstance(result, BaseException)]
    failed = [result for result in outcomes if isinstance(result, BaseException)]
    assert len(saved) == len(failed) == 1
    assert isinstance(failed[0], WikiPageConflict)
    page = await get_wiki_page(owner, original.path, partition=_LEGACY)
    assert page.content == saved[0].content
    assert page.content in {content.replace("09:00", "10:00"), content.replace("09:00", "11:00")}
