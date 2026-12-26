"""Integration contract for personal wiki page history and trash (``wiki_page_versions``).

The changes run through the production ``write_wiki`` / ``edit_wiki`` / ``delete_wiki`` ``Tool.run`` (``delete_wiki``
with its approval granted through the ``ApprovalManager``) on the shared memory and wiki harness; listing and restore
run through the service the ``/wiki`` endpoints call, with the explicit scope partition those endpoints pass. Storage
failures are real PostgreSQL errors raised by a trigger, never a patched function.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
import importlib
from typing import Any

from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from agentflow_core.bundled.tools.wiki.wiki_tools import delete_wiki, edit_wiki, move_wiki, write_wiki
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.database.tenant_provisioning import TenantProvisioner
from agentflow_core.database.wiki_store import WikiStore
from agentflow_core.execution.runtime_partition import PersonalScopePartition
from agentflow_core.models.approval_models import ApprovalStatus
from agentflow_core.wiki import WikiPageConflict, WikiPageExists, WikiPageNotFound, get_wiki_page
from agentflow_core.wiki.history_service import (
    WikiPageVersionNotFound,
    get_wiki_page_version,
    list_wiki_page_history_page,
    list_wiki_trash_page,
    restore_wiki_page_version,
)
from agentflow_core.wiki.wiki_service import wiki_version_token
from agentflow_core.workers.scheduled_job_handlers import handle_wiki_page_version_reaper
from tests.integration.tools.memory_wiki_harness import (
    UNPARTITIONED_WIKI,
    Tenant,
    error_summary,
    tool_error,
    tool_result,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.asyncio(loop_scope="module"),
]

_UNPARTITIONED = PersonalScopePartition(None)
_OTHER_PARTITION = "external:account:other"
_AGENT_ID = "agent-wiki-history"


def _ts(value: datetime) -> str:
    return wiki_version_token(value)


async def _versions(tenant: Tenant, path: str | None = None) -> list[dict[str, Any]]:
    return await tenant.sql(
        "SELECT id::text AS id, owner_user_id, scope_partition_key, path, content, created_at, updated_at, op, "
        "agent_id FROM wiki_page_versions WHERE (CAST(:path AS text) IS NULL OR path = :path) "
        "ORDER BY recorded_at, id",
        {"path": path},
    )


async def _in_tenant(tenant: Tenant, call: Any) -> Any:
    async with tenant_context(tenant.name):
        return await call


async def _delete(tenant: Tenant, path: str, updated_at: datetime, conversation_id: str) -> list[Any]:
    return await tenant.run(
        delete_wiki,
        {"path": path, "expected_updated_at": _ts(updated_at)},
        agent_id=_AGENT_ID,
        conversation_id=conversation_id,
        approval=ApprovalStatus.APPROVED,
    )


async def test_replace_edit_and_delete_each_record_exactly_one_prior_version(tenant: Tenant) -> None:
    """Fails when a replace, edit or approved delete records no version, more than one, the new content instead of
    the prior content, loses the prior created_at/updated_at or the acting agent, when a create or a move records
    a version, or when a move leaves the page's history at the old path."""
    created = tool_result(await tenant.run(write_wiki, {"path": "notes/plan.md", "content": "v1"}, agent_id=_AGENT_ID))
    assert "Wiki page saved: notes/plan.md" in created
    assert await _versions(tenant) == []
    v1 = await tenant.page("notes/plan.md")
    assert v1 is not None

    tool_result(
        await tenant.run(
            write_wiki,
            {"path": "notes/plan.md", "content": "v2 draft", "expected_updated_at": _ts(v1["updated_at"])},
            agent_id=_AGENT_ID,
        )
    )
    [replaced] = await _versions(tenant)
    assert {key: replaced[key] for key in ("owner_user_id", "scope_partition_key", "path", "content", "op")} == {
        "owner_user_id": tenant.user_id,
        "scope_partition_key": UNPARTITIONED_WIKI,
        "path": "notes/plan.md",
        "content": "v1",
        "op": "replaced",
    }
    assert (replaced["created_at"], replaced["updated_at"], replaced["agent_id"]) == (
        v1["created_at"],
        v1["updated_at"],
        _AGENT_ID,
    )

    v2 = await tenant.page("notes/plan.md")
    assert v2 is not None
    tool_result(
        await tenant.run(
            edit_wiki,
            {
                "path": "notes/plan.md",
                "old_text": "draft",
                "new_text": "final",
                "expected_updated_at": _ts(v2["updated_at"]),
            },
            agent_id=_AGENT_ID,
        )
    )
    versions = await _versions(tenant)
    assert [(row["op"], row["content"], row["updated_at"]) for row in versions] == [
        ("replaced", "v1", v1["updated_at"]),
        ("edited", "v2 draft", v2["updated_at"]),
    ]

    v3 = await tenant.page("notes/plan.md")
    assert v3 is not None
    moved = tool_result(
        await tenant.run(
            move_wiki,
            {
                "source_path": "notes/plan.md",
                "destination_path": "archive/plan.md",
                "expected_updated_at": _ts(v3["updated_at"]),
            },
        )
    )
    assert moved.startswith("Wiki page moved: notes/plan.md -> archive/plan.md")
    assert [(row["path"], row["op"], row["content"]) for row in await _versions(tenant)] == [
        ("archive/plan.md", "replaced", "v1"),
        ("archive/plan.md", "edited", "v2 draft"),
    ]

    archived = await tenant.page("archive/plan.md")
    assert archived is not None
    conversation_id = await tenant.create_conversation()
    deleted = tool_result(await _delete(tenant, "archive/plan.md", archived["updated_at"], conversation_id))
    assert deleted == "Wiki page deleted: archive/plan.md. The user can restore it from Wiki › Trash for 30 days."
    [trashed] = [row for row in await _versions(tenant, "archive/plan.md") if row["op"] == "deleted"]
    assert (trashed["op"], trashed["content"], trashed["created_at"], trashed["updated_at"], trashed["agent_id"]) == (
        "deleted",
        "v2 final",
        archived["created_at"],
        archived["updated_at"],
        _AGENT_ID,
    )
    assert await tenant.page("archive/plan.md") is None


async def test_a_failed_change_leaves_no_version(tenant: Tenant) -> None:
    """Fails when the version row is not written in the same transaction as the change: a replace, edit or delete
    whose page write is rejected by the database must leave the page and the history exactly as they were."""
    page = await tenant.seed_page("notes/locked.md", "# Locked\nkeep me")
    conversation_id = await tenant.create_conversation()
    await tenant.sql(
        "CREATE FUNCTION reject_wiki_page_change() RETURNS trigger LANGUAGE plpgsql AS "
        "$$ BEGIN RAISE EXCEPTION 'wiki page change rejected'; END $$"
    )
    await tenant.sql(
        "CREATE TRIGGER reject_wiki_page_change BEFORE UPDATE OR DELETE ON wiki_pages "
        "FOR EACH ROW EXECUTE FUNCTION reject_wiki_page_change()"
    )
    token = _ts(page["updated_at"])

    replace = tool_error(
        await tenant.run(write_wiki, {"path": "notes/locked.md", "content": "# Replaced", "expected_updated_at": token})
    )
    edit = tool_error(
        await tenant.run(
            edit_wiki,
            {"path": "notes/locked.md", "old_text": "keep me", "new_text": "edited", "expected_updated_at": token},
        )
    )
    delete = tool_error(await _delete(tenant, "notes/locked.md", page["updated_at"], conversation_id))

    assert [error_summary(error)[0] for error in (replace, edit, delete)] == ["STORAGE_UNAVAILABLE"] * 3
    assert await _versions(tenant) == []
    after = await tenant.page("notes/locked.md")
    assert after is not None and (after["content"], after["updated_at"]) == ("# Locked\nkeep me", page["updated_at"])

    await tenant.sql("DROP TRIGGER reject_wiki_page_change ON wiki_pages")
    tool_result(await _delete(tenant, "notes/locked.md", page["updated_at"], conversation_id))
    assert [row["op"] for row in await _versions(tenant)] == ["deleted"]


async def test_history_and_restore_are_scoped_to_the_owner_and_partition(tenant: Tenant) -> None:
    """Fails when another user or another scope partition can list, read or restore a version, or when listing
    returns a different user's or partition's versions."""
    page = await tenant.seed_page("projects/acme.md", "# Acme\nOwner: Priya")
    await tenant.seed_page("projects/acme.md", "# Acme (partition)", partition=_OTHER_PARTITION)
    await tenant.seed_page("projects/acme.md", "# Acme (other user)", owner=tenant.other_user_id)
    conversation_id = await tenant.create_conversation()
    tool_result(await _delete(tenant, "projects/acme.md", page["updated_at"], conversation_id))
    [version] = await _versions(tenant)
    other = PersonalScopePartition(_OTHER_PARTITION)

    mine = await _in_tenant(tenant, list_wiki_trash_page(tenant.user_id, limit=10, partition=_UNPARTITIONED))
    assert [entry.id for entry in mine.entries] == [version["id"]]
    for user_id, partition in ((tenant.other_user_id, _UNPARTITIONED), (tenant.user_id, other)):
        trash = await _in_tenant(tenant, list_wiki_trash_page(user_id, limit=10, partition=partition))
        history = await _in_tenant(
            tenant, list_wiki_page_history_page(user_id, "projects/acme.md", limit=10, partition=partition)
        )
        assert (trash.entries, history.entries) == ([], [])
        with pytest.raises(WikiPageVersionNotFound):
            await _in_tenant(tenant, get_wiki_page_version(user_id, version["id"], partition=partition))
        with pytest.raises(WikiPageVersionNotFound):
            await _in_tenant(
                tenant,
                restore_wiki_page_version(user_id, version["id"], expected_updated_at=None, partition=partition),
            )

    assert await tenant.page("projects/acme.md") is None
    assert (await tenant.page("projects/acme.md", partition=_OTHER_PARTITION))["content"] == "# Acme (partition)"
    assert (await tenant.page("projects/acme.md", owner=tenant.other_user_id))["content"] == "# Acme (other user)"
    assert len(await _versions(tenant)) == 1


async def test_restore_never_silently_overwrites_a_live_page(tenant: Tenant) -> None:
    """Fails when restoring into an occupied path without a token, or with a stale token, changes anything; when a
    token restore does not first keep the live content as a 'replaced' version; or when restoring a deleted page does
    not bring back identical content and created_at and take it out of the trash."""
    seeded = await tenant.seed_page("notes/brief.md", "# Brief\nOriginal")
    tool_result(
        await tenant.run(
            write_wiki,
            {
                "path": "notes/brief.md",
                "content": "# Brief\nRewritten",
                "expected_updated_at": _ts(seeded["updated_at"]),
            },
        )
    )
    [original] = await _versions(tenant)
    live = await tenant.page("notes/brief.md")
    assert live is not None

    with pytest.raises(WikiPageExists):
        await _in_tenant(
            tenant,
            restore_wiki_page_version(
                tenant.user_id, original["id"], expected_updated_at=None, partition=_UNPARTITIONED
            ),
        )
    with pytest.raises(WikiPageConflict):
        await _in_tenant(
            tenant,
            restore_wiki_page_version(
                tenant.user_id, original["id"], expected_updated_at=seeded["updated_at"], partition=_UNPARTITIONED
            ),
        )
    assert await tenant.page("notes/brief.md") == live
    assert len(await _versions(tenant)) == 1

    restored = await _in_tenant(
        tenant,
        restore_wiki_page_version(
            tenant.user_id, original["id"], expected_updated_at=live["updated_at"], partition=_UNPARTITIONED
        ),
    )
    assert (restored.content, restored.created_at) == ("# Brief\nOriginal", seeded["created_at"])
    assert restored.updated_at > live["updated_at"]
    assert [(row["op"], row["content"]) for row in await _versions(tenant)] == [
        ("replaced", "# Brief\nOriginal"),
        ("replaced", "# Brief\nRewritten"),
    ]

    conversation_id = await tenant.create_conversation()
    tool_result(await _delete(tenant, "notes/brief.md", restored.updated_at, conversation_id))
    trash = await _in_tenant(tenant, list_wiki_trash_page(tenant.user_id, limit=10, partition=_UNPARTITIONED))
    [trashed] = trash.entries
    with pytest.raises(WikiPageNotFound):
        await _in_tenant(
            tenant,
            restore_wiki_page_version(
                tenant.user_id, trashed.id, expected_updated_at=restored.updated_at, partition=_UNPARTITIONED
            ),
        )
    back = await _in_tenant(
        tenant,
        restore_wiki_page_version(tenant.user_id, trashed.id, expected_updated_at=None, partition=_UNPARTITIONED),
    )
    assert (back.content, back.created_at) == ("# Brief\nOriginal", seeded["created_at"])
    assert back.updated_at > restored.updated_at
    page = await _in_tenant(tenant, get_wiki_page(tenant.user_id, "notes/brief.md", partition=_UNPARTITIONED))
    assert page is not None and page.content.encode() == b"# Brief\nOriginal"
    assert (
        await _in_tenant(tenant, list_wiki_trash_page(tenant.user_id, limit=10, partition=_UNPARTITIONED))
    ).entries == []
    with pytest.raises(WikiPageVersionNotFound):
        await _in_tenant(tenant, get_wiki_page_version(tenant.user_id, trashed.id, partition=_UNPARTITIONED))


async def test_retention_caps_page_history_and_purges_expired_versions(tenant: Tenant) -> None:
    """Fails when a page keeps more than five replace/edit versions, the cap drops the newest ones or touches trash
    entries, the reaper leaves a version older than 30 days or removes a newer one, or history pages out of order."""
    current = await tenant.seed_page("notes/loop.md", "rev 0")
    for revision in range(1, 8):
        tool_result(
            await tenant.run(
                write_wiki,
                {
                    "path": "notes/loop.md",
                    "content": f"rev {revision}",
                    "expected_updated_at": _ts(current["updated_at"]),
                },
            )
        )
        current = await tenant.page("notes/loop.md")
        assert current is not None
    assert [row["content"] for row in await _versions(tenant, "notes/loop.md")] == [
        "rev 2",
        "rev 3",
        "rev 4",
        "rev 5",
        "rev 6",
    ]

    first = await _in_tenant(
        tenant, list_wiki_page_history_page(tenant.user_id, "notes/loop.md", limit=3, partition=_UNPARTITIONED)
    )
    assert first.has_more and first.next_cursor is not None
    rest = await _in_tenant(
        tenant,
        list_wiki_page_history_page(
            tenant.user_id, "notes/loop.md", cursor=first.next_cursor, limit=3, partition=_UNPARTITIONED
        ),
    )
    assert not rest.has_more
    assert [entry.size_chars for entry in first.entries + rest.entries] == [5] * 5
    assert [entry.id for entry in first.entries + rest.entries] == [
        row["id"] for row in reversed(await _versions(tenant, "notes/loop.md"))
    ]
    with pytest.raises(ValueError, match="does not match this wiki listing"):
        await _in_tenant(
            tenant, list_wiki_trash_page(tenant.user_id, cursor=first.next_cursor, limit=3, partition=_UNPARTITIONED)
        )

    old_page = await tenant.seed_page("notes/old.md", "old")
    conversation_id = await tenant.create_conversation()
    tool_result(await _delete(tenant, "notes/old.md", old_page["updated_at"], conversation_id))
    await tenant.sql(
        "UPDATE wiki_page_versions SET recorded_at = now() - interval '31 days' "
        "WHERE path = 'notes/old.md' OR content IN ('rev 2', 'rev 3')"
    )

    # Before the physical reaper runs, expired private content must already be unavailable.
    [expired] = await _versions(tenant, "notes/old.md")
    trash = await _in_tenant(tenant, list_wiki_trash_page(tenant.user_id, limit=10, partition=_UNPARTITIONED))
    history = await _in_tenant(
        tenant, list_wiki_page_history_page(tenant.user_id, "notes/loop.md", limit=10, partition=_UNPARTITIONED)
    )
    assert trash.entries == []
    assert [entry.id for entry in history.entries] == [
        row["id"]
        for row in reversed(await _versions(tenant, "notes/loop.md"))
        if row["content"] not in {"rev 2", "rev 3"}
    ]
    with pytest.raises(WikiPageVersionNotFound):
        await _in_tenant(tenant, get_wiki_page_version(tenant.user_id, expired["id"], partition=_UNPARTITIONED))
    with pytest.raises(WikiPageVersionNotFound):
        await _in_tenant(
            tenant,
            restore_wiki_page_version(
                tenant.user_id, expired["id"], expected_updated_at=None, partition=_UNPARTITIONED
            ),
        )
    # The locked DB boundary also refuses an expired version after an earlier successful service read.
    async with tenant_context(tenant.name):
        db = await get_database()
        assert await WikiStore(db).restore_wiki_page_version(
            tenant.user_id, expired["id"], scope_partition_key=None, expected_updated_at=None
        ) == ("version_not_found", None)
    assert await tenant.page("notes/old.md") is None
    assert len(await _versions(tenant)) == 6  # Reads/refused restore did not physically purge or resurrect content.

    assert await _in_tenant(tenant, handle_wiki_page_version_reaper(tenant.name, {})) == {
        "deleted_versions": 3,
        "retention_days": 30,
        "team_retention_days": 365,
    }
    assert [row["content"] for row in await _versions(tenant)] == ["rev 4", "rev 5", "rev 6"]


async def test_migration_creates_the_versions_table_on_a_tenant_database(tenant: Tenant) -> None:
    """Fails when the 0280 tenant migration does not create wiki_page_versions with its op check and indexes, or cannot
    be downgraded and re-applied. The revision's own steps run on the head schema: the chain cannot be walked back past
    the irreversible 0300_agent_lab_candidate_response_contract, after 0518 (whose own test proves the head schema)."""
    provisioner = TenantProvisioner()
    url = provisioner._build_connection_url(tenant.name, drivername="postgresql+psycopg").render_as_string(
        hide_password=False
    )
    migration = importlib.import_module("agentflow_core.migrations.versions.0280_wiki_page_versions")

    def run_step(step: Any) -> None:
        engine = sa.create_engine(url)
        try:
            with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
                step()
        finally:
            engine.dispose()

    async def schema() -> tuple[list[Any], list[Any], list[Any]]:
        columns = await tenant.sql(
            "SELECT column_name, data_type, is_nullable FROM information_schema.columns "
            "WHERE table_name = 'wiki_page_versions' ORDER BY ordinal_position"
        )
        indexes = await tenant.sql(
            "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'wiki_page_versions' ORDER BY indexname"
        )
        checks = await tenant.sql(
            "SELECT conname FROM pg_constraint WHERE conrelid = to_regclass('wiki_page_versions') AND contype = 'c'"
        )
        return columns, indexes, checks

    config = Config("alembic.ini")
    config.attributes["database_url"] = url
    await asyncio.to_thread(command.downgrade, config, "0517_pdf_vision_default")
    await asyncio.to_thread(run_step, migration.downgrade)
    assert await schema() == ([], [], [])
    await asyncio.to_thread(run_step, migration.upgrade)
    # 0280 creates naive timestamps; 0464 converts them to timestamptz.
    await asyncio.to_thread(
        run_step, importlib.import_module("agentflow_core.migrations.versions.0464_catalog_timestamptz").upgrade
    )
    columns, indexes, checks = await schema()
    assert [(row["column_name"], row["is_nullable"]) for row in columns] == [
        ("id", "NO"),
        ("owner_user_id", "NO"),
        ("scope_partition_key", "NO"),
        ("path", "NO"),
        ("content", "NO"),
        ("created_at", "NO"),
        ("updated_at", "NO"),
        ("op", "NO"),
        ("recorded_at", "NO"),
        ("agent_id", "YES"),
    ]
    assert {row["data_type"] for row in columns if row["column_name"].endswith("_at")} == {"timestamp with time zone"}
    assert [row["indexname"] for row in indexes] == [
        "idx_wiki_page_versions_owner_partition_path_recorded",
        "idx_wiki_page_versions_owner_partition_recorded",
        "wiki_page_versions_pkey",
    ]
    assert "(owner_user_id, scope_partition_key, recorded_at DESC)" in indexes[1]["indexdef"]
    assert [row["conname"] for row in checks] == ["ck_wiki_page_versions_op"]
    with pytest.raises(Exception, match="ck_wiki_page_versions_op"):
        await tenant.sql(
            "INSERT INTO wiki_page_versions (id, owner_user_id, scope_partition_key, path, content, created_at, "
            "updated_at, op) VALUES (gen_random_uuid(), 'u', 'p', 'a.md', 'x', now(), now(), 'moved')"
        )
