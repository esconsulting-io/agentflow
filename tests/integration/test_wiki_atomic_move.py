from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import os
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy import delete, select

from framework.database.connection import parse_database_url
from framework.database.migration_models import WikiPage
from framework.database.postgresql import PostgreSQLDatabase

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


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
            persisted = await session.get(WikiPage, (owner_user_id, path))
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
            other_destination = await session.get(WikiPage, (other_user_id, destination_path))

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
            destination = await session.get(WikiPage, (owner_user_id, destination_path))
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
