from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import os
from uuid import uuid4

import pytest
from sqlalchemy import delete, event, select

from agentflow_core.database.connection import parse_database_url
from agentflow_core.database.migration_models import WikiPage
from agentflow_core.database.postgresql import PostgreSQLSessionPool
from agentflow_core.database.wiki_store import UNPARTITIONED_WIKI_SCOPE_PARTITION_KEY, WikiStore
from agentflow_core.identity.scope_partition import canonical_scope_partition

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
]


async def test_personal_wiki_storage_is_exactly_partitioned_for_the_same_owner_and_path() -> None:
    database = PostgreSQLSessionPool(parse_database_url(os.environ["DATABASE_URL"]))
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
        legacy_status, legacy = await WikiStore(database).upsert_wiki_page(
            owner_user_id,
            path,
            "legacy parking marker",
            scope_partition_key=None,
            expected_updated_at=None,
            on_saved=None,
            history_op="replaced",
            agent_id=None,
        )
        legacy_only_status, legacy_only = await WikiStore(database).upsert_wiki_page(
            owner_user_id,
            legacy_only_path,
            "owner-only legacy marker",
            scope_partition_key=None,
            expected_updated_at=None,
            on_saved=None,
            history_op="replaced",
            agent_id=None,
        )
        downtown_status, downtown = await WikiStore(database).upsert_wiki_page(
            owner_user_id,
            path,
            "downtown parking marker",
            scope_partition_key=downtown_partition,
            expected_updated_at=None,
            on_saved=None,
            history_op="replaced",
            agent_id=None,
        )
        airport_status, airport = await WikiStore(database).upsert_wiki_page(
            owner_user_id,
            path,
            "airport parking marker",
            scope_partition_key=airport_partition,
            expected_updated_at=None,
            on_saved=None,
            history_op="replaced",
            agent_id=None,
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

        assert (
            await WikiStore(database).get_wiki_page(owner_user_id, path, scope_partition_key=None)
        ).content == "legacy parking marker"
        assert (
            await WikiStore(database).get_wiki_page(
                owner_user_id,
                path,
                scope_partition_key=downtown_partition,
            )
        ).content == "downtown parking marker"
        assert (
            await WikiStore(database).get_wiki_page(
                owner_user_id,
                path,
                scope_partition_key=airport_partition,
            )
        ).content == "airport parking marker"

        downtown_rows = await WikiStore(database).search_wiki_page_candidates(
            owner_user_id,
            "parking marker",
            scope_partition_key=downtown_partition,
            limit=10,
        )
        airport_rows = await WikiStore(database).list_wiki_page_summaries(
            owner_user_id,
            scope_partition_key=airport_partition,
            limit=10,
        )
        assert [row.content for row in downtown_rows] == ["downtown parking marker"]
        assert [row.scope_partition_key for row in airport_rows] == [airport_partition]
        relevant_downtown = await WikiStore(database).list_relevant_wiki_page_summaries(
            owner_user_id,
            scope_partition_key=downtown_partition,
            terms=["downtown"],
            limit=10,
        )
        assert [row.path for row in relevant_downtown] == [path]
        directory_rows = await WikiStore(database).list_wiki_directory_summaries(
            owner_user_id,
            scope_partition_key=downtown_partition,
            limit=10,
        )
        assert [(row.name, row.page_count) for row in directory_rows] == [("parking", 1)]
        tree_rows = await WikiStore(database).list_wiki_tree_entries(
            owner_user_id,
            scope_partition_key=downtown_partition,
            limit=10,
        )
        assert [(row.kind, row.path) for row in tree_rows] == [("directory", "parking")]

        moved_path = f"archive/{suffix}.md"
        move_status, moved = await WikiStore(database).move_wiki_page(
            owner_user_id,
            path,
            moved_path,
            scope_partition_key=downtown_partition,
            expected_updated_at=downtown.updated_at,
            agent_id=None,
        )
        assert move_status == "moved"
        assert moved is not None and moved.scope_partition_key == downtown_partition
        assert (
            await WikiStore(database).get_wiki_page(
                owner_user_id,
                path,
                scope_partition_key=downtown_partition,
            )
            is None
        )
        assert (
            await WikiStore(database).get_wiki_page(
                owner_user_id,
                path,
                scope_partition_key=airport_partition,
            )
        ).content == "airport parking marker"

        airport_update_status, updated_airport = await WikiStore(database).upsert_wiki_page(
            owner_user_id,
            path,
            "airport updated marker",
            scope_partition_key=airport_partition,
            expected_updated_at=airport.updated_at,
            on_saved=None,
            history_op="replaced",
            agent_id=None,
        )
        assert airport_update_status == "saved"
        assert updated_airport is not None and updated_airport.content == "airport updated marker"
        assert (
            await WikiStore(database).get_wiki_page(
                owner_user_id,
                moved_path,
                scope_partition_key=downtown_partition,
            )
        ).content == "downtown parking marker"

        wrong_partition_delete = await WikiStore(database).delete_wiki_page(
            owner_user_id,
            legacy_only_path,
            scope_partition_key=franchise_partition,
            expected_updated_at=legacy_only.updated_at,
            agent_id=None,
        )
        assert wrong_partition_delete == "not_found"
        missing_in_new_partition = await WikiStore(database).get_wiki_page(
            owner_user_id,
            legacy_only_path,
            scope_partition_key=downtown_partition,
        )
        assert missing_in_new_partition is None
        assert (
            await WikiStore(database).get_wiki_page(owner_user_id, legacy_only_path, scope_partition_key=None)
        ).content == "owner-only legacy marker"
    finally:
        async with database.async_session_factory() as session:
            await session.execute(delete(WikiPage).where(WikiPage.owner_user_id == owner_user_id))
            await session.commit()
        await database.close()


async def test_personal_wiki_list_query_counts_stay_constant_as_result_cardinality_grows() -> None:
    database = PostgreSQLSessionPool(parse_database_url(os.environ["DATABASE_URL"]))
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
        await WikiStore(database).list_wiki_page_summaries(
            owner_user_id,
            scope_partition_key=partition,
            limit=1,
        )
        one_row_list_queries = len(statements)
        statements.clear()
        await WikiStore(database).list_wiki_page_summaries(
            owner_user_id,
            scope_partition_key=partition,
            limit=25,
        )
        many_row_list_queries = len(statements)
        statements.clear()
        await WikiStore(database).list_wiki_tree_entries(
            owner_user_id,
            scope_partition_key=partition,
            limit=1,
        )
        one_row_tree_queries = len(statements)
        statements.clear()
        await WikiStore(database).list_wiki_tree_entries(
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
    database = PostgreSQLSessionPool(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    suffix = uuid4().hex
    owner_user_id = f"wiki-save-clock-{suffix}"
    path = f"clock/{suffix}.md"
    created_at = datetime(2026, 7, 13, 12, 0, 0, tzinfo=timezone.utc)
    future_updated_at = datetime(2099, 7, 13, 12, 1, 0, tzinfo=timezone.utc)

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

        # The stored token is decades ahead of the application clock, as after the clock moves backward.
        status, saved = await WikiStore(database).upsert_wiki_page(
            owner_user_id,
            path,
            "# Updated",
            expected_updated_at=future_updated_at,
            scope_partition_key=None,
            on_saved=None,
            history_op="replaced",
            agent_id=None,
        )

        assert status == "saved"
        assert saved is not None
        assert saved.updated_at == future_updated_at + timedelta(microseconds=1)

        stale_status, stale_page = await WikiStore(database).upsert_wiki_page(
            owner_user_id,
            path,
            "# Stale overwrite",
            expected_updated_at=future_updated_at,
            scope_partition_key=None,
            on_saved=None,
            history_op="replaced",
            agent_id=None,
        )
        assert (stale_status, stale_page) == ("conflict", None)

        async with database.async_session_factory() as session:
            persisted = await session.get(
                WikiPage,
                ("user", owner_user_id, UNPARTITIONED_WIKI_SCOPE_PARTITION_KEY, path),
            )
        assert persisted is not None
        assert persisted.content == "# Updated"
        assert persisted.updated_at == saved.updated_at
    finally:
        async with database.async_session_factory() as session:
            await session.execute(delete(WikiPage).where(WikiPage.owner_user_id == owner_user_id))
            await session.commit()
        await database.close()


async def test_wiki_move_preserves_page_and_distinguishes_cas_collision_and_owner_scope() -> None:
    database = PostgreSQLSessionPool(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    suffix = uuid4().hex
    owner_user_id = f"wiki-move-owner-{suffix}"
    other_user_id = f"wiki-move-other-{suffix}"
    created_at = datetime(2026, 7, 13, 12, 0, 0, tzinfo=timezone.utc)
    # Use a future CAS token to prove the move advances from the stored token,
    # rather than merely assigning the application clock.
    updated_at = datetime(2099, 7, 13, 12, 1, 0, tzinfo=timezone.utc)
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

        status, moved = await WikiStore(database).move_wiki_page(
            owner_user_id,
            source_path,
            destination_path,
            expected_updated_at=updated_at,
            scope_partition_key=None,
            agent_id=None,
        )

        assert status == "moved"
        assert moved is not None
        assert moved.owner_user_id == owner_user_id
        assert moved.path == destination_path
        assert moved.content == "# Original\n\nPreserve this content."
        assert moved.created_at == created_at
        assert moved.updated_at > updated_at

        stale_status, stale_page = await WikiStore(database).move_wiki_page(
            owner_user_id,
            stale_source_path,
            f"stale-destination/{suffix}.md",
            expected_updated_at=updated_at - timedelta(seconds=1),
            scope_partition_key=None,
            agent_id=None,
        )
        stale_collision_status, stale_collision_page = await WikiStore(database).move_wiki_page(
            owner_user_id,
            collision_source_path,
            collision_destination_path,
            expected_updated_at=updated_at - timedelta(seconds=1),
            scope_partition_key=None,
            agent_id=None,
        )
        collision_status, collision_page = await WikiStore(database).move_wiki_page(
            owner_user_id,
            collision_source_path,
            collision_destination_path,
            expected_updated_at=updated_at,
            scope_partition_key=None,
            agent_id=None,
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
                ("user", other_user_id, UNPARTITIONED_WIKI_SCOPE_PARTITION_KEY, destination_path),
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
    database = PostgreSQLSessionPool(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    suffix = uuid4().hex
    owner_user_id = f"wiki-move-race-{suffix}"
    source_paths = [f"race/source-a-{suffix}.md", f"race/source-b-{suffix}.md"]
    destination_path = f"race/destination-{suffix}.md"
    created_at = datetime(2026, 7, 13, 12, 0, 0, tzinfo=timezone.utc)
    updated_at = datetime(2026, 7, 13, 12, 1, 0, tzinfo=timezone.utc)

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
                WikiStore(database).move_wiki_page(
                    owner_user_id,
                    source_path,
                    destination_path,
                    expected_updated_at=updated_at,
                    scope_partition_key=None,
                    agent_id=None,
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
                ("user", owner_user_id, UNPARTITIONED_WIKI_SCOPE_PARTITION_KEY, destination_path),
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
