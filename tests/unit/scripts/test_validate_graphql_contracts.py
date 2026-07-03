from pathlib import Path

import pytest

from scripts import validate_graphql_contracts

pytestmark = pytest.mark.unit


def test_validate_api_root_requires_syncly_typedefs(tmp_path: Path) -> None:
    api_root = tmp_path / "api"
    api_root.mkdir()

    with pytest.raises(FileNotFoundError, match="typedefs"):
        validate_graphql_contracts._validate_api_root(api_root)


def test_validate_api_root_returns_resolved_api_repo_path(tmp_path: Path) -> None:
    api_root = tmp_path / "api"
    typedefs = api_root / "src" / "gql" / "typedefs.ts"
    typedefs.parent.mkdir(parents=True)
    typedefs.write_text("export const typeDefs = ``;\n", encoding="utf-8")

    assert validate_graphql_contracts._validate_api_root(api_root) == api_root.resolve()


def test_collect_documents_reports_unparseable_python_with_file_context(tmp_path: Path) -> None:
    source = tmp_path / "broken.py"
    source.write_text("query = '''query Broken { ok }'''\ndef nope(:\n", encoding="utf-8")

    documents, load_errors = validate_graphql_contracts._collect_documents([str(source)])

    assert documents == []
    assert len(load_errors) == 1
    assert source.as_posix() in load_errors[0]
    assert "invalid syntax" in load_errors[0]
