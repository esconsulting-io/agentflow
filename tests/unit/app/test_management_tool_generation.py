import pytest

from app.endpoints.management import _build_args_schema_from_code


def test_generated_args_schema_includes_empty_required_list() -> None:
    schema = _build_args_schema_from_code("def lookup(query: str = ''): return query")

    assert schema == {
        "type": "object",
        "properties": {"query": {"type": "string"}},
        "required": [],
    }


def test_generated_args_schema_includes_keyword_only_parameters_and_generic_types() -> None:
    schema = _build_args_schema_from_code(
        "def lookup(query: str, *, limit: int = 10, filters: dict[str, str], tags: list[str] | None = None): "
        "return query"
    )

    assert schema == {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "limit": {"type": "integer"},
            "filters": {"type": "object", "additionalProperties": {"type": "string"}},
            "tags": {
                "anyOf": [
                    {"type": "array", "items": {"type": "string"}},
                    {"type": "null"},
                ]
            },
        },
        "required": ["query", "filters"],
    }


@pytest.mark.parametrize(
    ("code", "message"),
    [
        ("async def lookup(query: str): return query", "must be synchronous"),
        ("def lookup(query: str, /): return query", "positional-only parameters are unsupported"),
        ("def lookup(*args): return args", r"may not declare \*args or \*\*kwargs"),
        ("def lookup(**kwargs): return kwargs", r"may not declare \*args or \*\*kwargs"),
        ("def lookup(query): return query", "must declare an explicit type annotation"),
        ("def lookup(value: complex): return value", "Unsupported generated tool annotation"),
        ("def lookup(value: Optional[str]): return value", "Unsupported generated tool annotation"),
        ("def lookup(value: set[str]): return value", "Unsupported generated tool container annotation"),
        ("def lookup(value: tuple[str, ...]): return value", "Unsupported generated tool container annotation"),
    ],
)
def test_generated_args_schema_rejects_functions_the_python_tool_runtime_cannot_call(
    code: str,
    message: str,
) -> None:
    with pytest.raises(ValueError, match=message):
        _build_args_schema_from_code(code)


def test_generated_args_schema_allows_helper_functions_after_the_entrypoint() -> None:
    schema = _build_args_schema_from_code(
        "def lookup(query: str) -> str:\n    return normalize(query)\n\n"
        "def normalize(value: str) -> str:\n    return value"
    )

    assert schema["properties"] == {"query": {"type": "string"}}
    assert schema["required"] == ["query"]


def test_generated_args_schema_matches_runtime_first_top_level_function() -> None:
    schema = _build_args_schema_from_code(
        "import json\n\ndef lookup(payload: dict[str, str]) -> str:\n    return json.dumps(payload)"
    )

    assert schema["properties"] == {"payload": {"type": "object", "additionalProperties": {"type": "string"}}}


def test_generated_args_schema_represents_pep604_unions_exactly() -> None:
    schema = _build_args_schema_from_code("def lookup(value: str | int | None): return value")

    assert schema["properties"]["value"] == {"anyOf": [{"type": "string"}, {"type": "integer"}, {"type": "null"}]}


def test_generated_args_schema_rejects_code_without_a_function() -> None:
    with pytest.raises(ValueError, match="does not define a function"):
        _build_args_schema_from_code("result = 1")
