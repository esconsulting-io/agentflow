"""Regression test for the search-models metadata-filter validator.

The validator at ``framework/knowledge/search_models.py`` rejected
``$eq``/``$ne``/``$in``/``$nin``/``$exists`` even though the SQL
compilation layer at ``framework/knowledge/mixins/metadata_filtering.py``
accepts them. The two surfaces must agree on the operator set, so this
test asserts each membership op the compiler supports also passes the
validator.
"""

from __future__ import annotations

import pytest

from framework.knowledge.mixins.metadata_filtering import _MEMBERSHIP_OPS, _RANGE_OPS
from framework.knowledge.search_models import (
    _METADATA_FIELD_OPERATORS,
    _validate_metadata_filters,
)

pytestmark = [pytest.mark.unit, pytest.mark.regression]


def test_field_operator_set_matches_compilation_layer():
    """``_METADATA_FIELD_OPERATORS`` must equal ``_RANGE_OPS | _MEMBERSHIP_OPS``."""
    assert _METADATA_FIELD_OPERATORS == _RANGE_OPS | _MEMBERSHIP_OPS


@pytest.mark.parametrize(
    "op,value",
    [
        ("$gte", 5),
        ("$lte", 100),
        ("$gt", 0),
        ("$lt", 1000),
        ("$eq", "foo"),
        ("$ne", "bar"),
        ("$in", ["a", "b", "c"]),
        ("$nin", ["x", "y"]),
        ("$exists", True),
    ],
)
def test_validator_accepts_every_compiler_supported_field_op(op: str, value):
    """Each compiler-supported op must pass the validator inside a field condition."""
    _validate_metadata_filters({"some_field": {op: value}})


def test_validator_rejects_unknown_field_op():
    """Unknown $-prefixed operators must still raise."""
    with pytest.raises(ValueError, match=r"Unsupported metadata filter operator '\$bogus'"):
        _validate_metadata_filters({"some_field": {"$bogus": 1}})


def test_validator_accepts_mixed_range_and_membership_in_one_condition():
    """``{"$gte": 5, "$ne": 3}`` is a real compiler use case ("≥ 5 AND ≠ 3")."""
    _validate_metadata_filters({"score": {"$gte": 5, "$ne": 3}})


def test_validator_accepts_logical_then_membership():
    _validate_metadata_filters(
        {
            "$and": [
                {"category": {"$in": ["a", "b"]}},
                {"deleted": {"$exists": False}},
            ]
        }
    )
