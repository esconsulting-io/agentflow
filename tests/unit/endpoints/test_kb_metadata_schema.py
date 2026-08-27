import pytest

from app.endpoints.knowledge_bases import filter as filter_endpoint
from framework.knowledge.base import Document

pytestmark = pytest.mark.unit


class _SchemaKB:
    name = "Platform docs"
    enrichment_schema = None

    async def list_documents(self, **_: object) -> list[Document]:
        return [Document(content="platform handbook", metadata={"team": "platform"})]


@pytest.mark.asyncio
async def test_metadata_schema_exposes_arbitrary_custom_key(monkeypatch: pytest.MonkeyPatch) -> None:
    kb = _SchemaKB()

    async def get_kb(_id: str, _current_user: object) -> _SchemaKB:
        return kb

    monkeypatch.setattr(filter_endpoint, "get_authorized_kb_from_database", get_kb)

    response = await filter_endpoint.get_kb_metadata_schema("kb-1", current_user=object())

    team = next(field for field in response["fields"] if field["value"] == "team")
    assert team["label"] == "Team"
    assert team["possibleValues"] == ["platform"]
