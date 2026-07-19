import pytest

from app.endpoints.management import _build_args_schema_from_code


def test_generated_args_schema_includes_empty_required_list() -> None:
    schema = _build_args_schema_from_code("def lookup(query: str = ''): return query")

    assert schema == {
        "type": "object",
        "properties": {"query": {"type": "string"}},
        "required": [],
    }


def test_generated_args_schema_rejects_code_without_a_function() -> None:
    with pytest.raises(ValueError, match="does not define a function"):
        _build_args_schema_from_code("result = 1")
