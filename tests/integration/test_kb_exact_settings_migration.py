"""Migration 0367 rewrites stored KB configs to the exact settings model on a real tenant database.

The test steps a migrated tenant back to 0366, seeds knowledge bases as the previous runtime stored them (raw rows
with ``tenant``, ``vector_db_type``, a null ``embedding_model`` and the previous fingerprint on their chunks), runs
the real Alembic upgrade, and then loads every KB through the exact runtime parser. A KB whose model and index are
proven keeps a current index under the new fingerprint (chunks and source custody restamped, no reindex flag); every
other KB is flagged for reindex with its chunks left as they were.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from alembic.config import Config
import pytest
import sqlalchemy as sa

from agentflow_core.database.connection import get_async_session
from agentflow_core.database.tenant_provisioning import TenantProvisioner
from agentflow_core.knowledge.kb_persistence import build_kb_cache_fingerprint, build_kb_config_dict
from agentflow_core.knowledge.knowledge_base import KnowledgeBase
from tests.fixtures.knowledge_bases import make_knowledge_base
from tests.fixtures.legacy_kb_rows import (
    DEFAULT_EMBEDDING_MODEL,
    insert_legacy_chunk,
    insert_legacy_kb,
    legacy_config,
    legacy_fingerprint,
)

pytestmark = [pytest.mark.integration, pytest.mark.database]

_REVISION = "0367_kb_exact_settings"
_BEFORE = "0366_kb_fixed_vector_fields"
_ROOT = Path(__file__).resolve().parents[2]
_LARGE = "openai/text-embedding-3-large"
_STALE = "e" * 64


def _alembic(tenant: str) -> Config:
    config = Config(str(_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(_ROOT / "agentflow_core" / "migrations"))
    config.attributes["database_url"] = (
        TenantProvisioner()._build_connection_url(tenant, drivername="postgresql").render_as_string(hide_password=False)
    )
    return config


async def _apply(tenant: str, revision: str, action: str) -> None:
    from tests.fixtures.migration_operations import apply_revision_operation

    await asyncio.to_thread(apply_revision_operation, _alembic(tenant).attributes["database_url"], revision, action)


async def _migrate(tenant: str, action: str, revision: str) -> None:
    from tests.fixtures.migration_operations import apply_revision_operation

    url = _alembic(tenant).attributes["database_url"]
    revisions = (
        (_REVISION, "0368_strip_kb_chunk_numbering_keys", "0380_drop_kb_query_processor_config")
        if revision == "head"
        else (_REVISION,)
    )
    if action == "downgrade":
        revisions = tuple(reversed(revisions))
    for target in revisions:
        await asyncio.to_thread(apply_revision_operation, url, target, action)


async def _sql(statement: str, params: dict[str, Any] | None = None) -> list[sa.Row]:
    async with get_async_session() as session, session.begin():
        result = await session.execute(sa.text(statement), params or {})
        return list(result.all()) if result.returns_rows else []


async def _config(kb_id: str) -> dict[str, Any]:
    return (await _sql("SELECT config FROM knowledge_bases WHERE id = :id", {"id": kb_id}))[0].config


async def _chunk_fingerprints(kb_id: str) -> set[str | None]:
    rows = await _sql(
        "SELECT DISTINCT chunk_metadata->>'kb_cache_fingerprint' AS f FROM kb_documents WHERE kb_id = :id",
        {"id": kb_id},
    )
    return {row.f for row in rows}


async def _loaded(kb_id: str) -> KnowledgeBase:
    kb = await KnowledgeBase.load_from_database(kb_id)
    assert kb is not None
    return kb


async def test_upgrade_pins_models_refingerprints_current_indexes_and_flags_the_rest(processing_tenant):
    await _migrate(processing_tenant, "downgrade", _BEFORE)
    await _sql(
        "UPDATE tenant_config SET llm_enabled_embedding_models = CAST(:models AS jsonb)",
        {"models": json.dumps([_LARGE])},
    )

    # No stored model; every chunk carries the fingerprint of the platform default model, which the tenant enabled
    # before it switched to the large model.
    uniform_config = legacy_config(multi_vector_fields=["title"], default_field_alphas={"title": 0.2})
    uniform_fp = legacy_fingerprint(uniform_config, DEFAULT_EMBEDDING_MODEL)
    uniform = await insert_legacy_kb({**uniform_config, "cache_fingerprint": uniform_fp})
    await insert_legacy_chunk(uniform, 0, uniform_fp)
    await insert_legacy_chunk(uniform, 1, uniform_fp)
    await _sql(
        "INSERT INTO kb_source_files (kb_id, document_id, object_key, source_file, state, generation, "
        "processing_fingerprint) VALUES (:kb_id, 'doc-0', :key, :key, 'indexed', gen_random_uuid(), :fp)",
        {"kb_id": uniform, "key": f"knowledge_bases/{uniform}/doc-0.md", "fp": uniform_fp},
    )

    # No stored model; chunks embedded with two different models.
    mixed_config = legacy_config()
    mixed = await insert_legacy_kb({**mixed_config, "cache_fingerprint": legacy_fingerprint(mixed_config)})
    await insert_legacy_chunk(mixed, 0, legacy_fingerprint(mixed_config))
    await insert_legacy_chunk(mixed, 1, legacy_fingerprint(mixed_config, _LARGE))

    # No stored model and no chunks.
    empty_config = legacy_config()
    empty = await insert_legacy_kb({**empty_config, "cache_fingerprint": legacy_fingerprint(empty_config)})

    # Explicit model, current index, plus malformed and retired keys the exact model rejects.
    explicit_config = legacy_config(
        embedding_model=_LARGE,
        chunking_strategy="bogus",
        default_title_alpha=1,
        multi_vector_fields=["description"],
        default_field_alphas={"description": 0.3, "title": 0.4},
        query_processor_config={"hyde": {"num_hypotheses": 2}},
        needs_reindex=False,
        legacy_knob="dropped",
    )
    del explicit_config["reranker_top_n"]
    explicit_fp = legacy_fingerprint(explicit_config, _LARGE, {"managed_by": "system_kb", "team": "ops"})
    explicit = await insert_legacy_kb(
        {**explicit_config, "cache_fingerprint": explicit_fp}, extra_metadata={"managed_by": "system_kb", "team": "ops"}
    )
    await insert_legacy_chunk(explicit, 0, explicit_fp)

    # Explicit model; its chunks were already stale before the upgrade.
    stale_config = legacy_config(embedding_model=DEFAULT_EMBEDDING_MODEL)
    stale = await insert_legacy_kb({**stale_config, "cache_fingerprint": legacy_fingerprint(stale_config)})
    await insert_legacy_chunk(stale, 0, _STALE)

    # Explicit model; one chunk predates fingerprint tracking.
    unstamped_config = legacy_config(embedding_model=DEFAULT_EMBEDDING_MODEL)
    unstamped_fp = legacy_fingerprint(unstamped_config)
    unstamped = await insert_legacy_kb({**unstamped_config, "cache_fingerprint": unstamped_fp})
    await insert_legacy_chunk(unstamped, 0, unstamped_fp)
    await insert_legacy_chunk(unstamped, 1, None)

    # A stale website KB is flagged for refresh as well.
    website_config = legacy_config(
        source_type="website",
        source_paths=["https://docs.example.test"],
        embedding_model=DEFAULT_EMBEDDING_MODEL,
        source_config={"processing_status": "ready", "website": {"max_crawl_depth": 2}},
    )
    website = await insert_legacy_kb({**website_config, "cache_fingerprint": legacy_fingerprint(website_config)})
    await insert_legacy_chunk(website, 0, _STALE)

    await _migrate(processing_tenant, "upgrade", _REVISION)
    # The current runtime parses configs without the key 0380 removes.
    await _apply(processing_tenant, "0380_drop_kb_query_processor_config", "upgrade")

    configs = {kb_id: await _config(kb_id) for kb_id in (uniform, mixed, empty, explicit, stale, unstamped, website)}
    assert {kb_id: config["embedding_model"] for kb_id, config in configs.items()} == {
        uniform: DEFAULT_EMBEDDING_MODEL,
        mixed: _LARGE,
        empty: _LARGE,
        explicit: _LARGE,
        stale: DEFAULT_EMBEDDING_MODEL,
        unstamped: DEFAULT_EMBEDDING_MODEL,
        website: DEFAULT_EMBEDDING_MODEL,
    }
    assert {kb_id for kb_id, config in configs.items() if config["source_config"].get("needs_reindex")} == {
        mixed,
        empty,
        stale,
        unstamped,
        website,
    }
    assert configs[website]["source_config"]["website"] == {"max_crawl_depth": 2, "needs_refresh": True}
    for config in configs.values():
        assert not {"tenant", "vector_db_type", "needs_reindex", "legacy_knob"} & set(config)

    explicit_settings = configs[explicit]
    assert explicit_settings["chunking_strategy"] is None
    assert explicit_settings["default_title_alpha"] == 1.0
    assert explicit_settings["default_field_alphas"] == {"description": 0.3}
    assert explicit_settings["reranker_top_n"] == 10

    # Every rewritten row parses exactly, and the migration stored the runtime's fingerprint.
    loaded = {kb_id: await _loaded(kb_id) for kb_id in configs}
    for kb_id, kb in loaded.items():
        assert build_kb_config_dict(kb)["cache_fingerprint"] == configs[kb_id]["cache_fingerprint"]
        assert kb.persisted_cache_fingerprint == configs[kb_id]["cache_fingerprint"]

    # Proven indexes stay current under the new fingerprint, in chunks and source custody.
    for kb_id, previous in ((uniform, uniform_fp), (explicit, explicit_fp)):
        current = build_kb_cache_fingerprint(loaded[kb_id])
        assert current != previous
        assert await _chunk_fingerprints(kb_id) == {current}
    custody = await _sql("SELECT processing_fingerprint FROM kb_source_files WHERE kb_id = :id", {"id": uniform})
    assert [row.processing_fingerprint for row in custody] == [build_kb_cache_fingerprint(loaded[uniform])]

    # Unproven indexes keep their chunks as stored and read as stale.
    assert await _chunk_fingerprints(mixed) == {
        legacy_fingerprint(mixed_config),
        legacy_fingerprint(mixed_config, _LARGE),
    }
    assert await _chunk_fingerprints(stale) == {_STALE}
    assert await _chunk_fingerprints(unstamped) == {build_kb_cache_fingerprint(loaded[unstamped]), None}
    assert await loaded[unstamped]._is_cache_valid() is False

    await _migrate(processing_tenant, "upgrade", "head")


async def test_downgrade_restores_rows_the_previous_release_can_load(processing_tenant):
    kb_id = await insert_legacy_kb(build_kb_config_dict(make_knowledge_base(tenant=processing_tenant)))

    await _migrate(processing_tenant, "downgrade", _BEFORE)

    assert (await _config(kb_id))["vector_db_type"] == "pgvector"
    await _migrate(processing_tenant, "upgrade", "head")
