"""Patch batches preserve unrelated content and reject invalid candidates atomically."""

from copy import deepcopy

from pydantic import TypeAdapter, ValidationError
import pytest

from agentflow_core.artifacts.content_edits import ArtifactContentPatch, apply_artifact_content_patch

ADAPTER = TypeAdapter(ArtifactContentPatch)


def test_text_batch_preserves_unicode_whitespace_and_shared_data():
    original = {"body": "## Staging\n  Run checks.\n## Production\n  Run checks.\n東京", "data": [1, 2]}
    patch = ADAPTER.validate_python(
        {
            "format": "text",
            "operations": [
                {
                    "path": "/body",
                    "old_text": "## Production\n  Run checks.",
                    "new_text": "## Production\n  Record checks.",
                },
                {"path": "/body", "old_text": "東京", "new_text": "東京 / Tokyo"},
            ],
        }
    )
    before = deepcopy(original)
    result = apply_artifact_content_patch(original, patch)
    assert result == {
        "body": "## Staging\n  Run checks.\n## Production\n  Record checks.\n東京 / Tokyo",
        "data": [1, 2],
    }
    assert original == before
    result["data"].append(3)
    assert original == before


@pytest.mark.parametrize("old", ["Run checks.", "missing", "  Run  checks."])
def test_bad_second_text_edit_does_not_mutate_the_input(old):
    original = {"body": "Run checks.\nRun checks.", "title": "Original"}
    patch = ADAPTER.validate_python(
        {
            "format": "text",
            "operations": [
                {"path": "/title", "old_text": "Original", "new_text": "Candidate"},
                {"path": "/body", "old_text": old, "new_text": "Changed"},
            ],
        }
    )
    with pytest.raises(ValueError, match="operation 2"):
        apply_artifact_content_patch(original, patch)
    assert original == {"body": "Run checks.\nRun checks.", "title": "Original"}


def test_structured_batch_uses_content_paths_and_preserves_the_input():
    original = {"a/b": {"~key": "Tokyo"}, "baseline": [10, 20], "series": []}
    patch = ADAPTER.validate_python(
        {
            "format": "json_patch",
            "operations": [
                {"op": "test", "path": "/baseline/0", "value": 10},
                {"op": "copy", "from": "/baseline", "path": "/scenario"},
                {"op": "replace", "path": "/scenario/0", "value": 20},
                {"op": "add", "path": "/series/-", "value": {"name": "Double", "values": [20, 40]}},
                {"op": "move", "from": "/a~1b/~0key", "path": "/city"},
                {"op": "remove", "path": "/a~1b"},
            ],
        }
    )
    result = apply_artifact_content_patch(original, patch)
    assert result == {
        "baseline": [10, 20],
        "scenario": [20, 20],
        "series": [{"name": "Double", "values": [20, 40]}],
        "city": "Tokyo",
    }
    assert original == {"a/b": {"~key": "Tokyo"}, "baseline": [10, 20], "series": []}


@pytest.mark.parametrize(
    "operations",
    [
        [{"op": "replace", "path": "/title", "value": "Candidate"}, {"op": "remove", "path": "/missing"}],
        [{"op": "test", "path": "/flag", "value": 1}],
        [{"op": "replace", "path": "", "value": []}],
        [{"op": "copy", "from": "/owner_user_id", "path": "/title"}],
    ],
)
def test_invalid_structured_batch_cannot_change_original(operations):
    original = {"title": "Original", "flag": True}
    with pytest.raises(ValueError):
        apply_artifact_content_patch(
            original, ADAPTER.validate_python({"format": "json_patch", "operations": operations})
        )
    assert original == {"title": "Original", "flag": True}


@pytest.mark.parametrize(
    "operation",
    [
        {"op": "replace", "path": "/title", "value": "new", "owner_user_id": "other"},
        {"op": "replace", "path": "/bad~path", "value": "new"},
        {"op": "replace", "path": "/title"},
    ],
)
def test_malformed_operations_are_rejected_before_application(operation):
    with pytest.raises(ValidationError):
        ADAPTER.validate_python({"format": "json_patch", "operations": [operation]})


@pytest.mark.parametrize("expected, accepted", [({"nested": [1.0, True]}, True), ({"nested": [1, 1]}, False)])
def test_json_tests_compare_numbers_numerically_but_keep_nested_booleans_distinct(expected, accepted):
    content = {"data": {"nested": [1, True]}}
    patch = ADAPTER.validate_python(
        {"format": "json_patch", "operations": [{"op": "test", "path": "/data", "value": expected}]}
    )
    if accepted:
        assert apply_artifact_content_patch(content, patch) == content
    else:
        with pytest.raises(ValueError, match="operation 1"):
            apply_artifact_content_patch(content, patch)


def test_repeated_nested_copies_cannot_expand_a_small_request_without_bound():
    content = {"data": {"body": "keep" * 1000}}
    patch = ADAPTER.validate_python(
        {
            "format": "json_patch",
            "operations": [{"op": "copy", "from": "/data", "path": f"/data/copy-{index}"} for index in range(12)],
        }
    )
    with pytest.raises(ValueError, match="staging budget"):
        apply_artifact_content_patch(content, patch)
    assert content == {"data": {"body": "keep" * 1000}}
