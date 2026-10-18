"""Direct framework callers cannot dispatch malformed metadata filters."""

import math

import pytest

from framework.knowledge.search_models import SearchParams

pytestmark = [pytest.mark.component, pytest.mark.knowledge]


@pytest.mark.parametrize(
    "filters,message",
    [
        ([], "must be a dict"),
        (False, "must be a dict"),
        (0, "must be a dict"),
        ({"$and": [False]}, "must be a dict"),
        ({"$or": {}}, "expects a list"),
        ({"$not": []}, "must be a dict"),
        ({"a": {}}, "conditions cannot be empty"),
        ({"a": {"$regex": "x"}}, "Unsupported metadata filter operator"),
        ({"a": {"$eq": {"x": 1}}}, "must be JSON scalars"),
        ({"a": {"$eq": []}}, "must be JSON scalars"),
        ({"a": {"$in": "x"}}, "membership expects a list"),
        ({"a": {"$nin": [None, {}]}}, "must be JSON scalars"),
        ({"a": {"$exists": 1}}, r"\$exists expects a bool"),
        ({"a": {"$gte": False}}, "expects a number or string"),
        ({"a": {"$lt": None}}, "expects a number or string"),
        ({"a": math.inf}, "numbers must be finite"),
        ({"a": {"$eq": math.nan}}, "numbers must be finite"),
        ({"$or": [{"a": 1}] * 101}, "lists cannot exceed"),
        ({"a": list(range(101))}, "lists cannot exceed"),
        ({"a": {"$eq": 1, "other": 2}}, "Unsupported metadata filter operator"),
        ({"$eq": 1}, "Unsupported metadata filter operator"),
        ({"x') OR TRUE --": 1}, "Invalid metadata filter field"),
        ({"$and": [{"field with space": 1}]}, "Invalid metadata filter field"),
    ],
)
def test_search_params_rejects_malformed_filters(filters, message):
    with pytest.raises(ValueError, match=message):
        SearchParams(metadata_filters=filters)


def test_search_params_rejects_excessive_filter_nesting():
    filters = {"value": 1}
    for _ in range(9):
        filters = {"$not": filters}
    with pytest.raises(ValueError, match="nesting cannot exceed 8 levels"):
        SearchParams(metadata_filters=filters)
