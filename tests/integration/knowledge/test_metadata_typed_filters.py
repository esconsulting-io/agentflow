"""Stored chunk identities selected by JSON scalar filters agree across both engines."""

import json
import os

import asyncpg
import pytest
import pytest_asyncio

from framework.knowledge.mixins.metadata_filtering import MetadataFilterMixin
from framework.knowledge.vectordb.pgvector_db import PGVectorDB

pytestmark = [pytest.mark.integration, pytest.mark.knowledge, pytest.mark.database]

ROWS = {
    "missing": {},
    "metadata_sql_null": {},
    "null": {"value": None},
    "empty": {"value": ""},
    "false": {"value": False},
    "true": {"value": True},
    "zero": {"value": 0},
    "one": {"value": 1},
    "one_float": {"value": 1.0},
    "two": {"value": 2},
    "ten": {"value": 10},
    "large_integer": {"value": 10**23},
    "large_float": {"value": 1e23},
    "string_zero": {"value": "0"},
    "string_false": {"value": "false"},
    "text": {"value": "Support"},
    "long_text": {"value": "Support Tier 2"},
    "array": {"value": [0, False]},
    "object": {"value": {"number": 0}},
    "earlier": {"created_date": "2023-12-31"},
    "created": {"created_date": "2024-01-01"},
    "modified": {"modified_date": "2024-02-01"},
}
PRESENT = set(ROWS) - {"missing", "metadata_sql_null", "earlier", "created", "modified"}


@pytest_asyncio.fixture
async def connection():
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        pytest.fail("DATABASE_URL is required for typed metadata PostgreSQL tests")
    conn = await asyncpg.connect(dsn.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        await conn.execute("CREATE TEMP TABLE typed_filter_chunks (id text PRIMARY KEY, chunk_metadata jsonb)")
        await conn.executemany(
            "INSERT INTO typed_filter_chunks VALUES ($1,$2)",
            [(key, None if key == "metadata_sql_null" else json.dumps(value)) for key, value in ROWS.items()],
        )
        yield conn
    finally:
        await conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "filters,expected",
    [
        ({"value": False}, {"false"}),
        ({"value": 0}, {"zero"}),
        ({"value": 1.0}, {"one", "one_float"}),
        ({"value": "0"}, {"string_zero"}),
        ({"value": "Support"}, {"text"}),
        ({"value": None}, {"null"}),
        ({"value": {"$eq": False}}, {"false"}),
        ({"value": {"$in": [None, ""]}}, {"null", "empty"}),
        ({"value": [False, 0]}, {"false", "zero"}),
        ({"value": {"$nin": [None, ""]}}, PRESENT - {"null", "empty"}),
        ({"value": {"$ne": False}}, PRESENT - {"false"}),
        ({"value": {"$exists": True}}, PRESENT),
        ({"value": {"$exists": False}}, set(ROWS) - PRESENT),
        ({"value": {"$exists": True, "$eq": None}}, {"null"}),
        ({"value": {"$exists": False, "$ne": None}}, set()),
        ({"value": {"$in": []}}, set()),
        ({"value": {"$nin": []}}, PRESENT),
        ({"value": {"$gte": 2, "$lt": 10}}, {"two"}),
        ({"value": {"$gt": 1, "$lte": 10, "$ne": 2}}, {"ten"}),
        ({"value": {"$gte": "0", "$lt": "Support"}}, {"string_zero"}),
        ({"$not": {"value": False}}, set(ROWS) - {"false"}),
        ({"$not": {"value": {"$exists": True}}}, set(ROWS) - PRESENT),
        ({"$and": [], "value": 0}, {"zero"}),
        ({"$or": []}, set()),
        ({"$not": {}}, set()),
        ({"$or": [{"value": False}, {"value": 0}], "$not": {"value": 0}}, {"false"}),
        ({"created_date": {"$gte": "2024-01-01"}}, {"created"}),
        (
            {"$or": [{"created_date": {"$gte": "2024-01-01"}}, {"modified_date": {"$gte": "2024-01-01"}}]},
            {"created", "modified"},
        ),
        (
            {"created_date": {"$exists": False}, "modified_date": {"$exists": False}},
            set(ROWS) - {"earlier", "created", "modified"},
        ),
        ({}, set(ROWS)),
        ({"value": 1e23}, {"large_integer", "large_float"}),
        ({"value": {"$gt": 10**23 - 1, "$lt": 10**23 + 1}}, {"large_integer", "large_float"}),
    ],
)
async def test_exact_chunk_ids_for_typed_filters(connection, filters, expected):
    db = PGVectorDB(dsn="postgresql://fixture", kb_id="fixture")
    where, params = db._compile_filters(filters, start_param=2)
    # Exercise real bound-parameter offsets rather than inspecting SQL text.
    selected = await connection.fetch(
        "SELECT id FROM typed_filter_chunks WHERE $1::boolean AND " + (where or "TRUE"), True, *params
    )
    assert {row["id"] for row in selected} == expected
    evaluator = MetadataFilterMixin()
    assert {key for key, metadata in ROWS.items() if evaluator.matches_metadata_filters(metadata, filters)} == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "filters,expected",
    [
        ({"date": "2024-01-01"}, {"literal"}),
        ({"date": {"$gte": "2024-01-01"}}, {"literal"}),
        ({"date": {"$exists": True}}, {"literal", "other", "literal_null"}),
        ({"date": {"$exists": False}}, set(ROWS)),
        ({"date": None}, {"literal_null"}),
        ({"date": {"$exists": True, "$ne": None}}, {"literal", "other"}),
        ({"$not": {"date": {"$exists": True}}}, set(ROWS)),
    ],
)
async def test_literal_date_field_does_not_search_creation_or_modification_dates(connection, filters, expected):
    # Business dates must retain their identity even when file timestamps coexist.
    rows = {
        "literal": {"date": "2024-01-01", "created_date": "1900-01-01", "modified_date": "1900-01-02"},
        "other": {"date": "2023-12-31", "created_date": "2024-01-01"},
        "literal_null": {"date": None},
    }
    await connection.executemany(
        "INSERT INTO typed_filter_chunks VALUES ($1,$2)", [(key, json.dumps(value)) for key, value in rows.items()]
    )
    db = PGVectorDB(dsn="postgresql://fixture", kb_id="fixture")
    where, params = db._compile_filters(filters)
    selected = await connection.fetch("SELECT id FROM typed_filter_chunks WHERE " + where, *params)
    assert {row["id"] for row in selected} == expected
    evaluator = MetadataFilterMixin()
    assert {
        key for key, metadata in (ROWS | rows).items() if evaluator.matches_metadata_filters(metadata, filters)
    } == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("session_timezone", ["UTC", "America/New_York"])
async def test_timestamp_strings_retain_offsets_and_do_not_assume_a_timezone(connection, session_timezone):
    rows = {
        "utc": {"event_time": "2024-03-01T00:30:00+00:00"},
        "offset": {"event_time": "2024-02-29T19:30:00-05:00"},
        "naive": {"event_time": "2024-03-01T00:30:00"},
        "invalid_calendar": {"event_time": "2024-02-30"},
    }
    await connection.executemany(
        "INSERT INTO typed_filter_chunks VALUES ($1,$2)", [(key, json.dumps(value)) for key, value in rows.items()]
    )
    await connection.execute("SELECT set_config('TimeZone', $1, false)", session_timezone)
    db = PGVectorDB(dsn="postgresql://fixture", kb_id="fixture")
    evaluator = MetadataFilterMixin()
    for filters, expected in [
        ({"event_time": rows["utc"]["event_time"]}, {"utc"}),
        ({"event_time": {"$gte": rows["utc"]["event_time"]}}, {"utc"}),
        ({"event_time": {"$gte": "2024-02-29", "$lt": "2024-03-01"}}, {"offset", "invalid_calendar"}),
    ]:
        where, params = db._compile_filters(filters)
        selected = await connection.fetch("SELECT id FROM typed_filter_chunks WHERE " + where, *params)
        assert {row["id"] for row in selected} == expected
        assert {
            key for key, metadata in rows.items() if evaluator.matches_metadata_filters(metadata, filters)
        } == expected
