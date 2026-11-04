from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
import os
from pathlib import Path
import sys
from unittest.mock import patch
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy import delete, event, select

from framework.database._wiki_mixin import UNPARTITIONED_WIKI_SCOPE_PARTITION_KEY
from framework.database.connection import parse_database_url
from framework.database.migration_models import WikiPage
from framework.database.postgresql import PostgreSQLDatabase
from framework.database.tenant_provisioning import TenantProvisioner
from framework.services.runtime_scope_policy_snapshot_service import canonical_scope_partition
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


def _sync_database_url(database_name: str) -> str:
    return (
        sa.engine.make_url(
            parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")
        )
        .set(database=database_name)
        .render_as_string(hide_password=False)
    )


@asynccontextmanager
async def _disposable_wiki_migration_database():
    database_name = f"wiki-migration-{uuid4().hex[:10]}"
    provisioner = TenantProvisioner()
    assert await provisioner.create_database(database_name)
    try:
        yield _sync_database_url(database_name)
    finally:
        await provisioner.deprovision_tenant(database_name, force=True, deprovision_s3_bucket=False)


async def _run_wiki_alembic(database_url: str, command: str, revision: str) -> tuple[int, str]:
    root = Path(__file__).parents[2]
    env = os.environ.copy()
    env["DATABASE_URL"] = database_url
    env["PYTHON_DOTENV_DISABLED"] = "1"
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "alembic",
        "-c",
        str(root / "alembic.ini"),
        command,
        revision,
        cwd=root,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    return process.returncode or 0, (stdout + stderr).decode(errors="replace")


async def test_personal_wiki_migration_quarantines_legacy_rows_and_expands_primary_key() -> None:
    owner_user_id = RealTestDataFactory.create_unique_id("wiki-migration-owner")
    async with _disposable_wiki_migration_database() as database_url:
        returncode, output = await _run_wiki_alembic(
            database_url,
            "upgrade",
            "0242_memory_embedding_provenance",
        )
        assert returncode == 0, output

        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        try:
            with engine.begin() as connection:
                connection.execute(
                    sa.text(
                        "INSERT INTO wiki_pages(owner_user_id, path, content) "
                        "VALUES (:owner_user_id, 'parking.md', 'legacy marker')"
                    ),
                    {"owner_user_id": owner_user_id},
                )

            returncode, output = await _run_wiki_alembic(database_url, "upgrade", "0243_personal_wiki_scope_partition")
            assert returncode == 0, output

            primary_key = sa.inspect(engine).get_pk_constraint("wiki_pages")
            assert primary_key["name"] == "pk_wiki_pages_owner_partition_path"
            assert primary_key["constrained_columns"] == ["owner_user_id", "scope_partition_key", "path"]

            with engine.begin() as connection:
                index_names = set(
                    connection.scalars(sa.text("SELECT indexname FROM pg_indexes WHERE tablename = 'wiki_pages'")).all()
                )
                assert "pk_wiki_pages_owner_partition_path" in index_names
                assert "ux_wiki_pages_owner_partition_path_0243" not in index_names
                connection.execute(
                    sa.text(
                        "UPDATE alembic_version SET version_num = '0242_memory_embedding_provenance' "
                        "WHERE version_num = '0243_personal_wiki_scope_partition'"
                    )
                )

            returncode, output = await _run_wiki_alembic(database_url, "upgrade", "0243_personal_wiki_scope_partition")
            assert returncode == 0, output

            with engine.begin() as connection:
                connection.execute(
                    sa.text(
                        "INSERT INTO wiki_pages(owner_user_id, path, content) "
                        "VALUES (:owner_user_id, 'old-writer.md', 'rolling rollback marker')"
                    ),
                    {"owner_user_id": owner_user_id},
                )
                legacy_partition = connection.scalar(
                    sa.text(
                        "SELECT scope_partition_key FROM wiki_pages "
                        "WHERE owner_user_id = :owner_user_id AND path = 'parking.md'"
                    ),
                    {"owner_user_id": owner_user_id},
                )
                assert legacy_partition == UNPARTITIONED_WIKI_SCOPE_PARTITION_KEY
                old_writer_partition = connection.scalar(
                    sa.text(
                        "SELECT scope_partition_key FROM wiki_pages "
                        "WHERE owner_user_id = :owner_user_id AND path = 'old-writer.md'"
                    ),
                    {"owner_user_id": owner_user_id},
                )
                assert old_writer_partition == UNPARTITIONED_WIKI_SCOPE_PARTITION_KEY

            returncode, output = await _run_wiki_alembic(
                database_url,
                "downgrade",
                "0242_memory_embedding_provenance",
            )
            assert returncode == 0, output
            assert "scope_partition_key" not in {
                column["name"] for column in sa.inspect(engine).get_columns("wiki_pages")
            }

            returncode, output = await _run_wiki_alembic(database_url, "upgrade", "head")
            assert returncode == 0, output

            with engine.begin() as connection:
                connection.execute(
                    sa.text(
                        "INSERT INTO wiki_pages(owner_user_id, scope_partition_key, path, content) "
                        "VALUES (:owner_user_id, 'runtime:test', 'parking.md', 'scoped marker')"
                    ),
                    {"owner_user_id": owner_user_id},
                )
                row_count = connection.scalar(
                    sa.text(
                        "SELECT count(*) FROM wiki_pages WHERE owner_user_id = :owner_user_id AND path = 'parking.md'"
                    ),
                    {"owner_user_id": owner_user_id},
                )
                assert row_count == 2
        finally:
            engine.dispose()


async def test_personal_wiki_storage_is_exactly_partitioned_for_the_same_owner_and_path() -> None:
    database = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    suffix = uuid4().hex
    owner_user_id = f"wiki-partition-owner-{suffix}"
    path = f"parking/{suffix}.md"
    legacy_only_path = f"legacy-only/{suffix}.md"
    downtown_partition = canonical_scope_partition(
        "tenant-a",
        [{"provider": "xas", "scopeType": "location", "scopeId": f"downtown-{suffix}"}],
    )
    airport_partition = canonical_scope_partition(
        "tenant-a",
        [{"provider": "xas", "scopeType": "location", "scopeId": f"airport-{suffix}"}],
    )
    franchise_partition = canonical_scope_partition(
        "tenant-a",
        [{"provider": "xas", "scopeType": "franchise", "scopeId": f"north-{suffix}"}],
    )

    try:
        legacy_status, legacy = await database.upsert_wiki_page(
            owner_user_id,
            path,
            "legacy parking marker",
            check_cas=True,
        )
        legacy_only_status, legacy_only = await database.upsert_wiki_page(
            owner_user_id,
            legacy_only_path,
            "owner-only legacy marker",
            check_cas=True,
        )
        downtown_status, downtown = await database.upsert_wiki_page(
            owner_user_id,
            path,
            "downtown parking marker",
            scope_partition_key=downtown_partition,
            check_cas=True,
        )
        airport_status, airport = await database.upsert_wiki_page(
            owner_user_id,
            path,
            "airport parking marker",
            scope_partition_key=airport_partition,
            check_cas=True,
        )

        assert (legacy_status, legacy_only_status, downtown_status, airport_status) == (
            "saved",
            "saved",
            "saved",
            "saved",
        )
        assert legacy is not None and legacy_only is not None and downtown is not None and airport is not None
        assert legacy.scope_partition_key is None
        assert downtown.scope_partition_key == downtown_partition
        assert airport.scope_partition_key == airport_partition

        assert (await database.get_wiki_page(owner_user_id, path)).content == "legacy parking marker"
        assert (
            await database.get_wiki_page(
                owner_user_id,
                path,
                scope_partition_key=downtown_partition,
            )
        ).content == "downtown parking marker"
        assert (
            await database.get_wiki_page(
                owner_user_id,
                path,
                scope_partition_key=airport_partition,
            )
        ).content == "airport parking marker"

        downtown_rows = await database.search_wiki_page_candidates(
            owner_user_id,
            "parking marker",
            scope_partition_key=downtown_partition,
            limit=10,
        )
        airport_rows = await database.list_wiki_page_summaries(
            owner_user_id,
            scope_partition_key=airport_partition,
            limit=10,
        )
        assert [row.content for row in downtown_rows] == ["downtown parking marker"]
        assert [row.scope_partition_key for row in airport_rows] == [airport_partition]
        assert (
            await database.count_wiki_pages(
                owner_user_id,
                scope_partition_key=downtown_partition,
            )
            == 1
        )
        assert (
            await database.count_wiki_pages(
                owner_user_id,
                scope_partition_key=airport_partition,
            )
            == 1
        )

        relevant_downtown = await database.list_relevant_wiki_page_summaries(
            owner_user_id,
            scope_partition_key=downtown_partition,
            terms=["downtown"],
            limit=10,
        )
        assert [row.path for row in relevant_downtown] == [path]
        directory_rows = await database.list_wiki_directory_summaries(
            owner_user_id,
            scope_partition_key=downtown_partition,
            limit=10,
        )
        assert [(row.name, row.page_count) for row in directory_rows] == [("parking", 1)]
        tree_rows = await database.list_wiki_tree_entries(
            owner_user_id,
            scope_partition_key=downtown_partition,
            limit=10,
        )
        assert [(row.kind, row.path) for row in tree_rows] == [("directory", "parking")]

        moved_path = f"archive/{suffix}.md"
        move_status, moved = await database.move_wiki_page(
            owner_user_id,
            path,
            moved_path,
            scope_partition_key=downtown_partition,
            expected_updated_at=downtown.updated_at,
        )
        assert move_status == "moved"
        assert moved is not None and moved.scope_partition_key == downtown_partition
        assert (
            await database.get_wiki_page(
                owner_user_id,
                path,
                scope_partition_key=downtown_partition,
            )
            is None
        )
        assert (
            await database.get_wiki_page(
                owner_user_id,
                path,
                scope_partition_key=airport_partition,
            )
        ).content == "airport parking marker"

        airport_update_status, updated_airport = await database.upsert_wiki_page(
            owner_user_id,
            path,
            "airport updated marker",
            scope_partition_key=airport_partition,
            expected_updated_at=airport.updated_at,
            check_cas=True,
        )
        assert airport_update_status == "saved"
        assert updated_airport is not None and updated_airport.content == "airport updated marker"
        assert (
            await database.get_wiki_page(
                owner_user_id,
                moved_path,
                scope_partition_key=downtown_partition,
            )
        ).content == "downtown parking marker"

        wrong_partition_delete = await database.delete_wiki_page(
            owner_user_id,
            legacy_only_path,
            scope_partition_key=franchise_partition,
            expected_updated_at=legacy_only.updated_at,
        )
        assert wrong_partition_delete == "not_found"
        missing_in_new_partition = await database.get_wiki_page(
            owner_user_id,
            legacy_only_path,
            scope_partition_key=downtown_partition,
        )
        assert missing_in_new_partition is None
        assert (await database.get_wiki_page(owner_user_id, legacy_only_path)).content == "owner-only legacy marker"
    finally:
        async with database.async_session_factory() as session:
            await session.execute(delete(WikiPage).where(WikiPage.owner_user_id == owner_user_id))
            await session.commit()
        await database.close()


async def test_personal_wiki_list_query_counts_stay_constant_as_result_cardinality_grows() -> None:
    database = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    assert database.engine is not None
    suffix = uuid4().hex
    owner_user_id = f"wiki-query-budget-{suffix}"
    partition = canonical_scope_partition(
        "tenant-a",
        [{"provider": "xas", "scopeType": "location", "scopeId": f"downtown-{suffix}"}],
    )
    statements: list[str] = []

    def record_statement(_connection, _cursor, statement, _parameters, _context, _executemany) -> None:
        statements.append(statement)

    try:
        async with database.async_session_factory() as session:
            session.add_all(
                [
                    WikiPage(
                        owner_user_id=owner_user_id,
                        scope_partition_key=partition,
                        path=f"projects/page-{index:02}.md",
                        content=f"marker {index}",
                    )
                    for index in range(25)
                ]
            )
            await session.commit()

        event.listen(database.engine.sync_engine, "before_cursor_execute", record_statement)
        await database.list_wiki_page_summaries(
            owner_user_id,
            scope_partition_key=partition,
            limit=1,
        )
        one_row_list_queries = len(statements)
        statements.clear()
        await database.list_wiki_page_summaries(
            owner_user_id,
            scope_partition_key=partition,
            limit=25,
        )
        many_row_list_queries = len(statements)
        statements.clear()
        await database.list_wiki_tree_entries(
            owner_user_id,
            scope_partition_key=partition,
            limit=1,
        )
        one_row_tree_queries = len(statements)
        statements.clear()
        await database.list_wiki_tree_entries(
            owner_user_id,
            scope_partition_key=partition,
            limit=25,
        )
        many_row_tree_queries = len(statements)

        assert (one_row_list_queries, many_row_list_queries) == (1, 1)
        assert (one_row_tree_queries, many_row_tree_queries) == (2, 2)
    finally:
        event.remove(database.engine.sync_engine, "before_cursor_execute", record_statement)
        async with database.async_session_factory() as session:
            await session.execute(delete(WikiPage).where(WikiPage.owner_user_id == owner_user_id))
            await session.commit()
        await database.close()


async def test_wiki_save_advances_cas_when_application_clock_moves_backward() -> None:
    database = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    suffix = uuid4().hex
    owner_user_id = f"wiki-save-clock-{suffix}"
    path = f"clock/{suffix}.md"
    created_at = datetime(2026, 7, 13, 12, 0, 0)
    future_updated_at = datetime(2099, 7, 13, 12, 1, 0)

    try:
        async with database.async_session_factory() as session:
            session.add(
                WikiPage(
                    owner_user_id=owner_user_id,
                    path=path,
                    content="# Original",
                    created_at=created_at,
                    updated_at=future_updated_at,
                )
            )
            await session.commit()

        with patch("framework.database._wiki_mixin.utc_now_naive", return_value=created_at):
            status, saved = await database.upsert_wiki_page(
                owner_user_id,
                path,
                "# Updated",
                expected_updated_at=future_updated_at,
                check_cas=True,
            )

        assert status == "saved"
        assert saved is not None
        assert saved.updated_at == future_updated_at + timedelta(microseconds=1)

        stale_status, stale_page = await database.upsert_wiki_page(
            owner_user_id,
            path,
            "# Stale overwrite",
            expected_updated_at=future_updated_at,
            check_cas=True,
        )
        assert (stale_status, stale_page) == ("conflict", None)

        async with database.async_session_factory() as session:
            persisted = await session.get(
                WikiPage,
                (owner_user_id, UNPARTITIONED_WIKI_SCOPE_PARTITION_KEY, path),
            )
        assert persisted is not None
        assert persisted.content == "# Updated"
        assert persisted.updated_at == saved.updated_at
    finally:
        async with database.async_session_factory() as session:
            await session.execute(delete(WikiPage).where(WikiPage.owner_user_id == owner_user_id))
            await session.commit()
        await database.close()


async def test_wiki_move_statement_preserves_page_and_distinguishes_cas_collision_and_owner_scope() -> None:
    database = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    suffix = uuid4().hex
    owner_user_id = f"wiki-move-owner-{suffix}"
    other_user_id = f"wiki-move-other-{suffix}"
    created_at = datetime(2026, 7, 13, 12, 0, 0)
    # Use a future CAS token to prove the move advances from the stored token,
    # rather than merely assigning the application clock.
    updated_at = datetime(2099, 7, 13, 12, 1, 0)
    source_path = f"projects/{suffix}.md"
    destination_path = f"archive/{suffix}.md"
    stale_source_path = f"stale/{suffix}.md"
    collision_source_path = f"collision-source/{suffix}.md"
    collision_destination_path = f"collision-destination/{suffix}.md"

    try:
        async with database.async_session_factory() as session:
            session.add_all(
                [
                    WikiPage(
                        owner_user_id=owner_user_id,
                        path=source_path,
                        content="# Original\n\nPreserve this content.",
                        created_at=created_at,
                        updated_at=updated_at,
                    ),
                    WikiPage(
                        owner_user_id=other_user_id,
                        path=destination_path,
                        content="# Other owner",
                        created_at=created_at,
                        updated_at=updated_at,
                    ),
                    WikiPage(
                        owner_user_id=owner_user_id,
                        path=stale_source_path,
                        content="# Stale source",
                        created_at=created_at,
                        updated_at=updated_at,
                    ),
                    WikiPage(
                        owner_user_id=owner_user_id,
                        path=collision_source_path,
                        content="# Collision source",
                        created_at=created_at,
                        updated_at=updated_at,
                    ),
                    WikiPage(
                        owner_user_id=owner_user_id,
                        path=collision_destination_path,
                        content="# Existing destination",
                        created_at=created_at,
                        updated_at=updated_at,
                    ),
                ]
            )
            await session.commit()

        status, moved = await database.move_wiki_page(
            owner_user_id,
            source_path,
            destination_path,
            expected_updated_at=updated_at,
        )

        assert status == "moved"
        assert moved is not None
        assert moved.owner_user_id == owner_user_id
        assert moved.path == destination_path
        assert moved.content == "# Original\n\nPreserve this content."
        assert moved.created_at == created_at
        assert moved.updated_at > updated_at

        stale_status, stale_page = await database.move_wiki_page(
            owner_user_id,
            stale_source_path,
            f"stale-destination/{suffix}.md",
            expected_updated_at=updated_at - timedelta(seconds=1),
        )
        stale_collision_status, stale_collision_page = await database.move_wiki_page(
            owner_user_id,
            collision_source_path,
            collision_destination_path,
            expected_updated_at=updated_at - timedelta(seconds=1),
        )
        collision_status, collision_page = await database.move_wiki_page(
            owner_user_id,
            collision_source_path,
            collision_destination_path,
            expected_updated_at=updated_at,
        )

        assert (stale_status, stale_page) == ("conflict", None)
        assert (stale_collision_status, stale_collision_page) == ("conflict", None)
        assert (collision_status, collision_page) == ("collision", None)

        async with database.async_session_factory() as session:
            owner_rows = (
                (await session.execute(select(WikiPage).where(WikiPage.owner_user_id == owner_user_id))).scalars().all()
            )
            other_destination = await session.get(
                WikiPage,
                (other_user_id, UNPARTITIONED_WIKI_SCOPE_PARTITION_KEY, destination_path),
            )

        owner_paths = {row.path for row in owner_rows}
        assert source_path not in owner_paths
        assert destination_path in owner_paths
        assert stale_source_path in owner_paths
        assert collision_source_path in owner_paths
        assert collision_destination_path in owner_paths
        assert other_destination is not None
        assert other_destination.content == "# Other owner"
    finally:
        async with database.async_session_factory() as session:
            await session.execute(delete(WikiPage).where(WikiPage.owner_user_id.in_([owner_user_id, other_user_id])))
            await session.commit()
        await database.close()


async def test_concurrent_wiki_moves_to_same_destination_have_one_winner_and_preserve_loser() -> None:
    database = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    suffix = uuid4().hex
    owner_user_id = f"wiki-move-race-{suffix}"
    source_paths = [f"race/source-a-{suffix}.md", f"race/source-b-{suffix}.md"]
    destination_path = f"race/destination-{suffix}.md"
    created_at = datetime(2026, 7, 13, 12, 0, 0)
    updated_at = datetime(2026, 7, 13, 12, 1, 0)

    try:
        async with database.async_session_factory() as session:
            session.add_all(
                [
                    WikiPage(
                        owner_user_id=owner_user_id,
                        path=source_path,
                        content=f"# Source {index}",
                        created_at=created_at,
                        updated_at=updated_at,
                    )
                    for index, source_path in enumerate(source_paths, 1)
                ]
            )
            await session.commit()

        results = await asyncio.gather(
            *(
                database.move_wiki_page(
                    owner_user_id,
                    source_path,
                    destination_path,
                    expected_updated_at=updated_at,
                )
                for source_path in source_paths
            )
        )

        assert sorted(status for status, _ in results) == ["collision", "moved"]
        moved_pages = [page for status, page in results if status == "moved"]
        assert len(moved_pages) == 1
        moved_page = moved_pages[0]
        assert moved_page is not None

        async with database.async_session_factory() as session:
            destination = await session.get(
                WikiPage,
                (owner_user_id, UNPARTITIONED_WIKI_SCOPE_PARTITION_KEY, destination_path),
            )
            remaining_sources = (
                (
                    await session.execute(
                        select(WikiPage).where(
                            WikiPage.owner_user_id == owner_user_id,
                            WikiPage.path.in_(source_paths),
                        )
                    )
                )
                .scalars()
                .all()
            )

        assert destination is not None
        assert destination.content == moved_page.content
        assert len(remaining_sources) == 1
        assert remaining_sources[0].content != destination.content
    finally:
        async with database.async_session_factory() as session:
            await session.execute(delete(WikiPage).where(WikiPage.owner_user_id == owner_user_id))
            await session.commit()
        await database.close()
