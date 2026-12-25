"""The available_mention_types block reports storage outages and propagates every other failure."""

import sys
from uuid import uuid4

import pytest
import sqlalchemy as sa

from agentflow_core.database.connection import get_async_session
import agentflow_core.prompts  # noqa: F401 - discover the production builders
from agentflow_core.prompts.block_registry import prompt_block_registry
from agentflow_core.prompts.errors import SkipPromptBlockCache

pytestmark = [pytest.mark.integration, pytest.mark.database]

mention_types_prompt = sys.modules[prompt_block_registry.get_block("available_mention_types").builder.__module__]


async def test_renders_the_tenant_catalog(processing_tenant):
    rendered = await mention_types_prompt.render()

    assert rendered.startswith("<available_mention_types>")
    assert '<type key="knowledge_base" label="Knowledge base" />' in rendered


async def test_storage_failure_skips_the_block_without_caching(processing_tenant):
    async with get_async_session() as session:
        await session.execute(sa.text("DROP TABLE mention_type_availability"))
        await session.commit()

    with pytest.raises(SkipPromptBlockCache) as skipped:
        await mention_types_prompt.render()

    assert skipped.value.content == ""


async def test_malformed_catalog_row_propagates(processing_tenant):
    async with get_async_session() as session:
        await session.execute(
            sa.text(
                "INSERT INTO mention_types (id, key, label, provider_key, source_config, created_at, updated_at) "
                "VALUES (:id, 'broken_type', 'Broken', 'broken', '[]'::jsonb, now(), now())"
            ),
            {"id": uuid4()},
        )
        await session.commit()

    with pytest.raises(ValueError, match="mention_types.source_config must be an object"):
        await mention_types_prompt.render()
