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


def metadata_expr(field: str) -> str:
    return (
        f"CASE WHEN COALESCE((chunk_metadata->'custom') ? '{field}', FALSE) "
        f"THEN chunk_metadata->'custom'->> '{field}' "
        f"ELSE chunk_metadata->> '{field}' END"
    )


def test_empty_filter_returns_empty(db: PGVectorDB):
    where, params = db._compile_filters(None)
    assert where == ""
    assert params == []

    where, params = db._compile_filters({})
    assert where == ""
    assert params == []


def test_scalar_equality_emits_text_cast(db: PGVectorDB):
    where, params = db._compile_filters({"category": "Support"})
    assert where == f"{metadata_expr('category')} = $1::text"
    assert params == ["Support"]


def test_in_list_emits_placeholder_tuple(db: PGVectorDB):
    where, params = db._compile_filters({"urgency": ["Critical", "High"]})
    assert where == f"{metadata_expr('urgency')} IN ($1::text, $2::text)"
    assert params == ["Critical", "High"]


def test_in_list_for_date_field_casts_both_sides(db: PGVectorDB):
    # Date fields go through ``_to_param`` which coerces ISO strings to
    # ``datetime.date``. Without matching casts on both column and
    # placeholder, Postgres would end up comparing text to a date bind —
    # fragile and dependent on server coercion rules. Scalar/range paths
    # already do ``::date`` on both sides; IN-list must too.
    import datetime as dt

    where, params = db._compile_filters({"created_date": ["2024-01-01", "2024-02-01"]})
    assert where == f"({metadata_expr('created_date')})::date IN ($1::date, $2::date)"
    assert params == [dt.date(2024, 1, 1), dt.date(2024, 2, 1)]


def test_empty_in_list_emits_false_not_invalid_sql(db: PGVectorDB):
    # Postgres rejects ``IN ()`` as a syntax error. ``x in empty-set`` is
    # semantically never true, so the compiled fragment should short-circuit
    # to ``FALSE`` without crashing the query at dispatch time.
    where, params = db._compile_filters({"urgency": []})
    assert where == "FALSE"
    assert params == []


@pytest.mark.parametrize(
    "bad_field",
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
def test_field_name_injection_rejected(db: PGVectorDB, bad_field: str):
    # Field keys are spliced into SQL literal positions (JSON path
    # operators can't be parameterized by asyncpg), so caller-controlled
    # keys must be a plain identifier. Anything else is an injection
    # attempt or typo — reject loudly, don't quietly sanitize.
    with pytest.raises(ValueError, match="Invalid metadata filter field"):
        db._compile_filters({bad_field: "value"})


@pytest.mark.parametrize("bad_field", ["x'; DROP", '__"__'])
def test_field_name_injection_rejected_inside_and(db: PGVectorDB, bad_field: str):
    # Recursion through ``$and`` / ``$or`` must also validate field names.
    with pytest.raises(ValueError, match="Invalid metadata filter field"):
        db._compile_filters({"$and": [{bad_field: "value"}]})


def test_range_on_arbitrary_field_uses_text_comparison(db: PGVectorDB):
    # ``$gte`` on a non-date field falls back to text comparison — fine for
    # ISO-8601 strings and same-width numerics, the pre-existing contract.
    where, params = db._compile_filters({"score": {"$gte": "0.5", "$lt": "1.0"}})
    assert f"{metadata_expr('score')} >= $1::text" in where
    assert f"{metadata_expr('score')} < $2::text" in where
    assert params == ["0.5", "1.0"]


def test_date_field_coerces_iso_string_and_casts_to_date(db: PGVectorDB):
    import datetime as dt

    where, params = db._compile_filters({"created_date": {"$gte": "2024-01-01"}})
    assert where == f"(({metadata_expr('created_date')})::date >= $1::date)"
    assert params == [dt.date(2024, 1, 1)]


def test_and_composition(db: PGVectorDB):
    where, params = db._compile_filters({"$and": [{"category": "Support"}, {"sentiment": "positive"}]})
    assert where == f"({metadata_expr('category')} = $1::text AND {metadata_expr('sentiment')} = $2::text)"
    assert params == ["Support", "positive"]


def test_or_composition(db: PGVectorDB):
    where, params = db._compile_filters({"$or": [{"a": "x"}, {"b": "y"}]})
    assert where == f"({metadata_expr('a')} = $1::text OR {metadata_expr('b')} = $2::text)"
    assert params == ["x", "y"]


def test_not_composition(db: PGVectorDB):
    where, params = db._compile_filters({"$not": {"category": "spam"}})
    assert where == f"NOT ({metadata_expr('category')} = $1::text)"
    assert params == ["spam"]


def test_logical_and_field_siblings_are_conjoined_with_stable_parameter_offsets(db: PGVectorDB):
    filters = {
        "$and": [{"status": "active"}],
        "$or": [{"category": "Support"}, {"category": "Sales"}],
        "$not": {"priority": "low"},
        "region": "EU",
    }

    where, params = db._compile_filters(filters, start_param=4)

    assert where == (
        f"({metadata_expr('status')} = $4::text)"
        f" AND ({metadata_expr('category')} = $5::text OR {metadata_expr('category')} = $6::text)"
        f" AND NOT ({metadata_expr('priority')} = $7::text)"
        f" AND {metadata_expr('region')} = $8::text"
    )
    assert params == ["active", "Support", "Sales", "low", "EU"]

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

    assert where == f"(TRUE OR {metadata_expr('category')} = $1::text) AND {metadata_expr('region')} = $2::text"
    assert params == ["Support", "EU"]

    evaluator = MetadataFilterMixin()
    assert evaluator.matches_metadata_filters({"category": "Engineering", "region": "EU"}, filters) is True
    assert evaluator.matches_metadata_filters({"category": "Support", "region": "US"}, filters) is False


def test_date_alias_expands_to_created_or_modified(db: PGVectorDB):
    # ``date`` is aliased to match either ``created_date`` or ``modified_date``.
    where, params = db._compile_filters({"date": {"$gte": "2024-01-01"}})
    assert f"({metadata_expr('created_date')})::date >= $1::date" in where
    assert f"({metadata_expr('modified_date')})::date >= $2::date" in where
    # The filter binds the same value twice — once per candidate column.
    assert len(params) == 2


def test_start_param_offsets_all_placeholders(db: PGVectorDB):
    where, params = db._compile_filters(
        {"category": "Support", "sentiment": "positive"},
        start_param=5,
    )
    # Both scalar equalities should emit ``$5`` and ``$6``, never ``$1``/``$2``.
    assert "$5::text" in where
    assert "$6::text" in where
    assert "$1" not in where
    assert params == ["Support", "positive"]


def test_start_param_offsets_in_list(db: PGVectorDB):
    where, params = db._compile_filters(
        {"urgency": ["Critical", "High", "Medium"]},
        start_param=3,
    )
    assert where == f"{metadata_expr('urgency')} IN ($3::text, $4::text, $5::text)"
    assert params == ["Critical", "High", "Medium"]


def test_start_param_offsets_range(db: PGVectorDB):
    where, params = db._compile_filters(
        {"score": {"$gte": "0.5", "$lte": "1.0"}},
        start_param=4,
    )
    # Both range legs should honour the offset.
    assert "$4::text" in where
    assert "$5::text" in where
    assert params == ["0.5", "1.0"]


def test_arbitrary_custom_metadata_key_matches_legacy_nested_rows(db: PGVectorDB):
    where, params = db._compile_filters({"team": "platform"})

    assert where == f"{metadata_expr('team')} = $1::text"
    assert params == ["platform"]


def test_exists_checks_top_level_and_legacy_custom_metadata(db: PGVectorDB):
    where, params = db._compile_filters({"team": {"$exists": True}})

    assert where == "(COALESCE((chunk_metadata ? 'team' OR (chunk_metadata->'custom') ? 'team'), FALSE))"
    assert params == []


def test_exists_false_is_null_safe_when_legacy_custom_metadata_is_absent(db: PGVectorDB):
    where, params = db._compile_filters({"team": {"$exists": False}})

    assert where == "(NOT (COALESCE((chunk_metadata ? 'team' OR (chunk_metadata->'custom') ? 'team'), FALSE)))"
    assert params == []


def test_authoritative_source_file_column_wins_over_custom_metadata(db: PGVectorDB):
    where, params = db._compile_filters({"source_file": "source.txt"})

    assert where == f"COALESCE(source_file, {metadata_expr('source_file')}) = $1::text"
    assert params == ["source.txt"]
