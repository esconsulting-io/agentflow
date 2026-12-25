import importlib

from fastapi import HTTPException
from pydantic import ValidationError
import pytest

from agentflow_core.app.endpoints.knowledge_bases.processors import validate_kb_icon_request
from agentflow_core.app.endpoints.knowledge_bases.update import UpdateKnowledgeBaseRequest

_ICON_MIGRATION = importlib.import_module("agentflow_core.migrations.versions.0128_canonical_ui_icon_keys")
_MIGRATION_CANONICAL_ICON_KEYS = tuple(sorted({*_ICON_MIGRATION._ICON_RENAMES.values(), "database"}))


@pytest.mark.parametrize("icon", ["book-open", "book_open", "document-text", "unknown", " book "])
def test_create_icon_validation_rejects_legacy_and_unknown_keys(icon: str) -> None:
    with pytest.raises(HTTPException, match="exact supported UI icon key"):
        validate_kb_icon_request(icon)


def test_update_icon_validation_rejects_legacy_key() -> None:
    with pytest.raises(ValidationError, match="exact supported UI icon key"):
        UpdateKnowledgeBaseRequest(icon="book-open")


@pytest.mark.parametrize("icon", _MIGRATION_CANONICAL_ICON_KEYS)
def test_create_and_update_accept_every_canonical_migration_target(icon: str) -> None:
    validate_kb_icon_request(icon)
    assert UpdateKnowledgeBaseRequest(icon=icon).icon == icon


def test_update_icon_validation_rejects_non_string_json_value() -> None:
    with pytest.raises(ValidationError):
        UpdateKnowledgeBaseRequest(icon=1)
