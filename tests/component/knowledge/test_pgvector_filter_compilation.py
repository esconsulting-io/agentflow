"""Unit tests for ``PGVectorDB._compile_filters``.

``_compile_filters`` is how we push metadata filters into the SQL ``WHERE``
clause. Pushing into SQL is what lets the filter run *before* ``LIMIT top_k``
— otherwise a selective filter against unfavourable vector rankings can
silently return zero rows even when matches exist further down.

These tests lock in:
  * placeholder numbering (``start_param`` offset)
  * exact-match, IN-list, range, and ``$and``/``$or``/``$not`` shapes
  * date coercion for known-date fields
  * empty input is a no-op
"""

from __future__ import annotations

import pytest

from framework.knowledge.mixins.metadata_filtering import MetadataFilterMixin
from framework.knowledge.vectordb.pgvector_db import PGVectorDB


@pytest.fixture
def db() -> PGVectorDB:
    # Explicit DSN bypasses the tenant-context requirement; the pool is
    # lazy-initialised so no connection is opened.
    return PGVectorDB(table_name="kb_test", dsn="postgres://fake/db", kb_id="kb-1")


def test_empty_filter_returns_empty(db: PGVectorDB):
    where, params = db._compile_filters(None)
    assert where == ""
    assert params == []

    where, params = db._compile_filters({})
    assert where == ""
    assert params == []


def test_scalar_equality_emits_text_cast(db: PGVectorDB):
    where, params = db._compile_filters({"category": "Support"})
    assert "jsonb_typeof(chunk_metadata->'custom') = 'object'" in where
    assert where.endswith(" = $2::text")
    assert params == ["category", "Support"]


def test_in_list_emits_placeholder_tuple(db: PGVectorDB):
    where, params = db._compile_filters({"urgency": ["Critical", "High"]})
    assert " IN ($2::text, $3::text)" in where
    assert params == ["urgency", "Critical", "High"]


def test_in_list_for_date_field_casts_both_sides(db: PGVectorDB):
    # Date fields go through ``_to_param`` which coerces ISO strings to
    # ``datetime.date``. Without matching casts on both column and
    # placeholder, Postgres would end up comparing text to a date bind —
    # fragile and dependent on server coercion rules. Scalar/range paths
    # already do ``::date`` on both sides; IN-list must too.
    import datetime as dt

    where, params = db._compile_filters({"created_date": ["2024-01-01", "2024-02-01"]})
    assert "::date IN ($2::date, $3::date)" in where
    assert params == ["created_date", dt.date(2024, 1, 1), dt.date(2024, 2, 1)]


def test_empty_in_list_emits_false_not_invalid_sql(db: PGVectorDB):
    # Postgres rejects ``IN ()`` as a syntax error. ``x in empty-set`` is
    # semantically never true, so the compiled fragment should short-circuit
    # to ``FALSE`` without crashing the query at dispatch time.
    where, params = db._compile_filters({"urgency": []})
    assert where == "FALSE"
    assert params == []


@pytest.mark.parametrize(
    "field",
    [
        "x') = 'y' UNION SELECT * FROM users --",
        "foo; DROP TABLE kb",
        "foo'--",
        "field with space",
        "",
        "1_starts_with_digit",
        "hyphen-field",
        "dot.path",
    ],
)
def test_json_metadata_keys_are_bound_as_parameters(db: PGVectorDB, field: str):
    # JSON keys are values, not SQL identifiers. Binding them supports every
    # valid JSON key and keeps punctuation out of the SQL text.
    where, params = db._compile_filters({field: "value"})

    assert "$1::text" in where
    if field:
        assert field not in where
    assert params == [field, "value"]


@pytest.mark.parametrize("field", ["x'; DROP", '__"__'])
def test_bound_json_metadata_keys_remain_safe_inside_and(db: PGVectorDB, field: str):
    where, params = db._compile_filters({"$and": [{field: "value"}]})

    assert "$1::text" in where
    assert field not in where
    assert params == [field, "value"]


def test_range_on_arbitrary_field_uses_text_comparison(db: PGVectorDB):
    # ``$gte`` on a non-date field falls back to text comparison — fine for
    # ISO-8601 strings and same-width numerics, the pre-existing contract.
    where, params = db._compile_filters({"score": {"$gte": "0.5", "$lt": "1.0"}})
    assert " >= $2::text" in where
    assert " < $3::text" in where
    assert params == ["score", "0.5", "1.0"]


def test_date_field_coerces_iso_string_and_casts_to_date(db: PGVectorDB):
    import datetime as dt

    where, params = db._compile_filters({"created_date": {"$gte": "2024-01-01"}})
    assert "::date >= $2::date" in where
    assert params == ["created_date", dt.date(2024, 1, 1)]


def test_and_composition(db: PGVectorDB):
    where, params = db._compile_filters({"$and": [{"category": "Support"}, {"sentiment": "positive"}]})
    assert " = $2::text AND " in where
    assert where.endswith(" = $4::text)")
    assert params == ["category", "Support", "sentiment", "positive"]


def test_or_composition(db: PGVectorDB):
    where, params = db._compile_filters({"$or": [{"a": "x"}, {"b": "y"}]})
    assert " = $2::text OR " in where
    assert where.endswith(" = $4::text)")
    assert params == ["a", "x", "b", "y"]


def test_not_composition(db: PGVectorDB):
    where, params = db._compile_filters({"$not": {"category": "spam"}})
    assert where.startswith("NOT (")
    assert where.endswith(" = $2::text)")
    assert params == ["category", "spam"]


def test_logical_and_field_siblings_are_conjoined_with_stable_parameter_offsets(db: PGVectorDB):
    filters = {
        "$and": [{"status": "active"}],
        "$or": [{"category": "Support"}, {"category": "Sales"}],
        "$not": {"priority": "low"},
        "region": "EU",
    }

    where, params = db._compile_filters(filters, start_param=4)

    assert all(f"${index}::text" in where for index in range(4, 14))
    assert " AND NOT (" in where
    assert params == [
        "status",
        "active",
        "category",
        "Support",
        "category",
        "Sales",
        "priority",
        "low",
        "region",
        "EU",
    ]

    evaluator = MetadataFilterMixin()
    assert (
        evaluator.matches_metadata_filters(
            {"status": "active", "category": "Support", "priority": "high", "region": "EU"}, filters
        )
        is True
    )
    assert evaluator.matches_metadata_filters({"status": "inactive", "region": "EU"}, filters) is False
    assert (
        evaluator.matches_metadata_filters({"status": "active", "category": "Support", "region": "US"}, filters)
        is False
    )
    assert (
        evaluator.matches_metadata_filters(
            {"status": "active", "category": "Engineering", "priority": "high", "region": "EU"}, filters
        )
        is False
    )
    assert (
        evaluator.matches_metadata_filters(
            {"status": "active", "category": "Support", "priority": "low", "region": "EU"}, filters
        )
        is False
    )


@pytest.mark.parametrize(
    ("filters", "expected_where", "expected_match"),
    [
        ({"$and": []}, "TRUE", True),
        ({"$or": []}, "FALSE", False),
        ({"$not": {}}, "NOT (TRUE)", False),
    ],
)
def test_empty_logical_forms_preserve_in_memory_identities(
    db: PGVectorDB,
    filters: dict,
    expected_where: str,
    expected_match: bool,
):
    where, params = db._compile_filters(filters)

    assert where == expected_where
    assert params == []
    assert MetadataFilterMixin().matches_metadata_filters({"category": "Support"}, filters) is expected_match


def test_nested_empty_logical_form_still_conjoins_ordinary_sibling(db: PGVectorDB):
    filters = {
        "$or": [{"$and": []}, {"category": "Support"}],
        "region": "EU",
    }

    where, params = db._compile_filters(filters)

    assert where.startswith("(TRUE OR ")
    assert " = $2::text) AND " in where
    assert where.endswith(" = $4::text")
    assert params == ["category", "Support", "region", "EU"]

    evaluator = MetadataFilterMixin()
    assert evaluator.matches_metadata_filters({"category": "Engineering", "region": "EU"}, filters) is True
    assert evaluator.matches_metadata_filters({"category": "Support", "region": "US"}, filters) is False


def test_date_alias_expands_to_created_or_modified(db: PGVectorDB):
    import datetime as dt

    # ``date`` is aliased to match either ``created_date`` or ``modified_date``.
    where, params = db._compile_filters({"date": {"$gte": "2024-01-01"}})
    assert where.count("::date >= ") == 2
    assert params == ["created_date", dt.date(2024, 1, 1), "modified_date", dt.date(2024, 1, 1)]


def test_start_param_offsets_all_placeholders(db: PGVectorDB):
    where, params = db._compile_filters(
        {"category": "Support", "sentiment": "positive"},
        start_param=5,
    )
    # Both scalar equalities should emit ``$5`` and ``$6``, never ``$1``/``$2``.
    assert all(f"${index}::text" in where for index in range(5, 9))
    assert "$1" not in where
    assert params == ["category", "Support", "sentiment", "positive"]


def test_start_param_offsets_in_list(db: PGVectorDB):
    where, params = db._compile_filters(
        {"urgency": ["Critical", "High", "Medium"]},
        start_param=3,
    )
    assert " IN ($4::text, $5::text, $6::text)" in where
    assert params == ["urgency", "Critical", "High", "Medium"]


def test_start_param_offsets_range(db: PGVectorDB):
    where, params = db._compile_filters(
        {"score": {"$gte": "0.5", "$lte": "1.0"}},
        start_param=4,
    )
    # Both range legs should honour the offset.
    assert all(f"${index}::text" in where for index in range(4, 7))
    assert params == ["score", "0.5", "1.0"]


def test_arbitrary_custom_metadata_key_matches_legacy_nested_rows(db: PGVectorDB):
    where, params = db._compile_filters({"team": "platform"})

    assert where.endswith(" = $2::text")
    assert params == ["team", "platform"]


def test_exists_checks_top_level_and_legacy_custom_metadata(db: PGVectorDB):
    where, params = db._compile_filters({"team": {"$exists": True}})

    assert where == (
        "(COALESCE((chunk_metadata ? $1::text OR "
        "(jsonb_typeof(chunk_metadata->'custom') = 'object' "
        "AND (chunk_metadata->'custom') ? $1::text)), FALSE))"
    )
    assert params == ["team"]


def test_exists_false_is_null_safe_when_legacy_custom_metadata_is_absent(db: PGVectorDB):
    where, params = db._compile_filters({"team": {"$exists": False}})

    assert where == (
        "(NOT (COALESCE((chunk_metadata ? $1::text OR "
        "(jsonb_typeof(chunk_metadata->'custom') = 'object' "
        "AND (chunk_metadata->'custom') ? $1::text)), FALSE)))"
    )
    assert params == ["team"]


def test_authoritative_source_file_column_wins_over_custom_metadata(db: PGVectorDB):
    where, params = db._compile_filters({"source_file": "source.txt"})

    assert where.startswith("COALESCE(source_file, CASE WHEN ")
    assert where.endswith(" = $2::text")
    assert params == ["source_file", "source.txt"]
