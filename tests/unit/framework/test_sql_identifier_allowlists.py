"""QRY-5: identifiers interpolated into SQL are accepted only from a closed allowlist at the interpolation site."""

from unittest.mock import AsyncMock

import pytest

from agentflow_core.catalog_authoring.content_catalog_store import ContentCatalogStore
from agentflow_core.database.agent_assignment_store import _ASSIGNMENT_RESOURCE_COLUMNS, _assignment_identifiers
from agentflow_core.knowledge.file_access import managed_file_read_predicate
from agentflow_core.knowledge.kb_config import KB_VECTOR_FIELDS
from agentflow_core.knowledge.vectordb.pgvector_db import _VECTOR_COLUMNS
from agentflow_core.memory.store import _recall_scope_filter


@pytest.mark.parametrize(("table", "column"), sorted(_ASSIGNMENT_RESOURCE_COLUMNS.items()))
def test_assignment_identifiers_accept_known_pairs(table: str, column: str) -> None:
    assert _assignment_identifiers(table, column) == (table, column)


@pytest.mark.parametrize(
    ("table", "column"),
    [
        ("agent_skills", "artifact_id"),
        ("agents", "id"),
        ("agent_skills; DROP TABLE agents", "skill_id"),
    ],
)
def test_assignment_identifiers_reject_unknown_pairs(table: str, column: str) -> None:
    with pytest.raises(ValueError, match="Unknown assignment table"):
        _assignment_identifiers(table, column)


@pytest.mark.parametrize(
    ("table", "fields"),
    [
        ("tools", {"name": "x"}),
        ("skills", {"name": "x", "label": "not a skill column"}),
        ("artifacts", {"name = name; --": "x"}),
    ],
)
async def test_catalog_upsert_rejects_unknown_table_or_column(table: str, fields: dict[str, str]) -> None:
    session = AsyncMock()
    with pytest.raises(ValueError, match="Unknown catalog upsert"):
        await ContentCatalogStore._upsert_catalog_row(None, session, table=table, row_id="id", fields=fields)
    session.execute.assert_not_awaited()


def test_managed_file_read_predicate_accepts_only_positional_text_array_placeholders() -> None:
    assert "document_id <> ALL($3::text[])" in managed_file_read_predicate("$3::text[]")
    for bad in ("$0::text[]", ":denied", "$2", "$2::text[]) OR true --"):
        with pytest.raises(ValueError, match="placeholder"):
            managed_file_read_predicate(bad)


def test_recall_scope_filter_interpolates_only_known_kinds() -> None:
    assert "kind = 'core'" in _recall_scope_filter("core")
    assert "kind =" not in _recall_scope_filter()
    with pytest.raises(ValueError, match="Unknown memory kind"):
        _recall_scope_filter("core' OR '1'='1")  # type: ignore[arg-type]


def test_vector_columns_are_the_body_and_fixed_field_columns() -> None:
    assert {"embedding", *(f"{field}_embedding" for field in KB_VECTOR_FIELDS)} == _VECTOR_COLUMNS
