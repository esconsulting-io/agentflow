"""An imported skill retains metadata and requirements through real HTTP/PG writes."""

from __future__ import annotations

import os
from uuid import UUID, uuid4

from httpx import ASGITransport, AsyncClient
import pytest

from agentflow_core.app.asgi import app
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.catalog_authoring.content_catalog_store import ContentCatalogStore
from agentflow_core.database.connection import close_database, get_database, set_current_tenant
from agentflow_core.skills import get_skill_by_id, list_skills
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_import_create_reload_and_edit_preserve_frontmatter(app_dependency_overrides) -> None:
    tenant = os.environ["TENANT"]
    name = f"portable-{uuid4().hex[:12]}"
    set_current_tenant(tenant)
    await close_database()
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|tenant-admin"),
        email="admin@example.com",
        tenant_name=tenant,
        token_scopes=["agentflow:admin"],
    )
    app_dependency_overrides[get_current_user] = lambda: principal
    skill_id = copy_id = None
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            preview = await client.post(
                "/api/v1/skills/preview",
                json={
                    "files": {
                        "SKILL.md": f"""---
name: {name}
description: Verify portable skill imports.
license: MIT
compatibility: Requires git
metadata: {{author: example, version: "1"}}
required_tools: [load_skill]
allowed-tools: [Read, Bash]
argument-hint: "[query]"
vendor-options: {{enabled: true, nested: [null, 2]}}
---
Instructions only.
""",
                        "references/setup.md": "Use the approved configuration.\n",
                    }
                },
            )
            assert preview.status_code == 200, preview.text
            draft = preview.json()
            assert draft["required_tools"] == ["load_skill"]
            assert draft["frontmatter"] == {
                "license": "MIT",
                "compatibility": "Requires git",
                "metadata": {"author": "example", "version": "1"},
                "allowed-tools": ["Read", "Bash"],
                "argument-hint": "[query]",
                "vendor-options": {"enabled": True, "nested": [None, 2]},
            }
            db = await get_database()
            assert await list_skills(db=db, names=[name], include_unavailable=True) == []
            created = await client.post("/api/v1/skills", json=draft)
            assert created.status_code == 201, created.text
            skill_id = created.json()["id"]
            reloaded = await client.get(f"/api/v1/skills/{skill_id}")
            assert reloaded.status_code == 200, reloaded.text
            assert reloaded.json()["frontmatter"] == draft["frontmatter"]
            assert reloaded.json()["required_tools"] == ["load_skill"]
            assert reloaded.json()["body"] == "Instructions only."
            edited = await client.patch(
                f"/api/v1/skills/{skill_id}",
                json={"body": "Revised instructions.", "expected_revision": reloaded.json()["revision"]},
            )
            assert edited.status_code == 200, edited.text
            skill = await get_skill_by_id(db, UUID(skill_id), include_unavailable=False)
            assert skill is not None
            assert skill.body == "Revised instructions."
            assert skill.frontmatter == draft["frontmatter"]
            assert skill.required_tools == frozenset({"load_skill"})
            assert not skill.is_available_for_runtime(frozenset({"Read", "Bash"}))
            assert skill.is_available_for_runtime(frozenset({"load_skill"}))
            metadata_edit = await client.patch(
                f"/api/v1/skills/{skill_id}",
                json={"frontmatter": {**draft["frontmatter"], "license": "Apache-2.0"}},
            )
            assert metadata_edit.status_code == 200, metadata_edit.text
            assert metadata_edit.json()["frontmatter"]["license"] == "Apache-2.0"
            assert metadata_edit.json()["frontmatter"]["allowed-tools"] == ["Read", "Bash"]
            exported = await client.get(f"/api/v1/skills/{skill_id}/export")
            assert exported.status_code == 200, exported.text
            document = exported.json()
            assert document == {
                **draft,
                "body": "Revised instructions.",
                "frontmatter": {**draft["frontmatter"], "license": "Apache-2.0"},
            }
            copy = await client.post("/api/v1/skills", json={**document, "name": f"{name}-copy"})
            assert copy.status_code == 201, copy.text
            copy_id = copy.json()["id"]
            copied = await client.get(f"/api/v1/skills/{copy_id}/export")
            assert copied.json() == {**document, "name": f"{name}-copy"}
    finally:
        if copy_id is not None:
            await ContentCatalogStore(await get_database()).delete_db_skill(copy_id)
        if skill_id is not None:
            db = await get_database()
            await ContentCatalogStore(db).delete_db_skill(skill_id)
        await close_database()
        set_current_tenant(None)


async def test_plain_markdown_upload_can_be_previewed_saved_and_reloaded(app_dependency_overrides) -> None:
    """A successful plain-file preview must also satisfy the real catalog write contract."""
    tenant = os.environ["TENANT"]
    name = f"meeting-notes-{uuid4().hex[:12]}"
    body = "# Meeting notes\n\nKeep **all** decisions and [sources](https://example.com)."
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|tenant-admin"),
        email="admin@example.com",
        tenant_name=tenant,
        token_scopes=["agentflow:admin"],
    )
    app_dependency_overrides[get_current_user] = lambda: principal
    skill_id = None
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            preview = await client.post("/api/v1/skills/preview", json={"files": {f"{name}.md": body}})
            assert preview.status_code == 200, preview.text
            draft = preview.json()
            assert (draft["name"], draft["description"], draft["body"], draft["frontmatter"]) == (
                name,
                "Meeting notes",
                body,
                {},
            )
            created = await client.post("/api/v1/skills", json=draft)
            assert created.status_code == 201, created.text
            skill_id = created.json()["id"]
            reloaded = await client.get(f"/api/v1/skills/{skill_id}/export")
            assert reloaded.status_code == 200, reloaded.text
            assert reloaded.json() == draft
    finally:
        if skill_id is not None:
            await ContentCatalogStore(await get_database()).delete_db_skill(skill_id)
