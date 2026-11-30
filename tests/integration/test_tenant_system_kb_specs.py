"""Each tenant's system KB specs are its own value.

KB templates gated to one tenant must never reach another tenant's catalog,
even when two tenants' specs are built concurrently in one process, and
building them must not change the framework-wide registry.

Real Postgres; skipped without DATABASE_URL. Template bindings read the owned
tenant's ``tenant_config``; the catalog sync writes its ``knowledge_bases``.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest
import sqlalchemy as sa

from framework.bootstrap import tenant_bootstrap
from framework.content_sources import ContentSource
from framework.database.connection import get_database
from framework.knowledge import kb_templates
from framework.knowledge.system_kbs import SYSTEM_KB_SPECS, load_tenant_system_kb_specs

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]

OTHER_TENANT = "other-tenant"


def _write_template(root: Path, *, key: str, kb_id: str, name: str, tenant: str) -> None:
    (root / f"{key}.txt").write_text(f"{name} source", encoding="utf-8")
    template_dir = root / key
    template_dir.mkdir(parents=True)
    (template_dir / "KB.yaml").write_text(
        f"""
schema_version: 1
kind: knowledge_base_template
id: {kb_id}
name: {name}
description: {name} for one tenant
tenants: [{tenant}]
agents: [MainAgent]
source:
  type: file
  path: ../{key}.txt
""",
        encoding="utf-8",
    )


async def test_concurrent_tenant_kb_specs_stay_with_their_tenant(owned_tenant, monkeypatch, tmp_path):
    root = tmp_path / "knowledge_bases"
    root.mkdir()
    _write_template(
        root, key="owned_docs", kb_id="d1c2b3a4-0000-4000-8000-000000000001", name="Owned Docs", tenant=owned_tenant
    )
    _write_template(
        root, key="other_docs", kb_id="d1c2b3a4-0000-4000-8000-000000000002", name="Other Docs", tenant=OTHER_TENANT
    )
    content_sources = kb_templates.content_sources
    monkeypatch.setattr(
        kb_templates,
        "content_sources",
        lambda kind, **kwargs: (*content_sources(kind, **kwargs), ContentSource("extension", root)),
    )
    framework_specs = dict(SYSTEM_KB_SPECS)

    owned_specs, other_specs = await asyncio.gather(
        load_tenant_system_kb_specs(owned_tenant), load_tenant_system_kb_specs(OTHER_TENANT)
    )

    assert "Owned Docs" in {spec.name for spec in owned_specs}
    assert "Other Docs" not in {spec.name for spec in owned_specs}
    assert "Other Docs" in {spec.name for spec in other_specs}
    assert "Owned Docs" not in {spec.name for spec in other_specs}
    assert framework_specs == SYSTEM_KB_SPECS

    db = await get_database()
    await tenant_bootstrap._sync_knowledge_bases(db, owned_tenant)

    async with db.async_session_factory() as session:
        names = set(
            (
                await session.execute(
                    sa.text(
                        "SELECT name FROM knowledge_bases WHERE is_active = true "
                        'AND extra_metadata @> \'{"managed_by": "system_kb"}\'::jsonb'
                    )
                )
            ).scalars()
        )
    assert "Owned Docs" in names
    assert "Other Docs" not in names
