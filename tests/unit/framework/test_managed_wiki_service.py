from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.dialects import postgresql

from framework.wiki import managed_wiki_service
from framework.wiki.managed_wiki_service import ManagedWikiPageData, managed_wiki_page_is_readable

pytestmark = pytest.mark.unit


def _page(*, owner_scope_id: str = "hq-1", status: str = "published") -> ManagedWikiPageData:
    now = datetime(2026, 8, 12)
    return ManagedWikiPageData(
        id="00000000-0000-4000-8000-000000000123",
        provider="external",
        owner_scope_type="hq",
        owner_scope_id=owner_scope_id,
        path="operations/playbook.md",
        content="# Playbook",
        status=status,  # type: ignore[arg-type]
        created_by_user_id="admin-1",
        created_at=now,
        updated_at=now,
    )


def _principal(*, enabled: bool, include_hq: bool = True):
    path = [{"scopeType": "product", "scopeId": "product-1"}]
    if include_hq:
        path.append({"scopeType": "hq", "scopeId": "hq-1"})
    path.append({"scopeType": "account", "scopeId": "athens"})
    return SimpleNamespace(
        runtime_provider="external",
        runtime_scope_path=path,
        runtime_context={
            "effectiveConfigDetail": {
                "resourceDecisions": [
                    {
                        "version": "v1",
                        "resource_type": "wiki",
                        "resource_id": "00000000-0000-4000-8000-000000000123",
                        "strategy": "partitioned",
                        "binding_action": "add" if enabled else "remove",
                        "enabled": enabled,
                        "scope_type": "hq",
                        "scope_id": "hq-1",
                        "registered": True,
                    }
                ]
            }
        },
    )


def test_hq_managed_page_is_readable_by_descendant_with_positive_decision() -> None:
    assert managed_wiki_page_is_readable(_page(), _principal(enabled=True)) is True


@pytest.mark.parametrize(
    "page,principal",
    [
        (_page(), _principal(enabled=False)),
        (_page(), _principal(enabled=True, include_hq=False)),
        (_page(owner_scope_id="sibling-hq"), _principal(enabled=True)),
        (_page(status="draft"), _principal(enabled=True)),
    ],
)
def test_managed_page_denies_remove_wrong_ancestry_sibling_and_draft(page, principal) -> None:
    assert managed_wiki_page_is_readable(page, principal) is False


class _SessionContext:
    def __init__(self, session: Any) -> None:
        self.session = session

    async def __aenter__(self) -> Any:
        return self.session

    async def __aexit__(self, *_args: Any) -> None:
        return None


@pytest.mark.asyncio
async def test_managed_wiki_upsert_is_one_atomic_on_conflict_statement(monkeypatch: pytest.MonkeyPatch) -> None:
    row = SimpleNamespace(
        id="00000000-0000-4000-8000-000000000123",
        provider="external",
        owner_scope_type="account",
        owner_scope_id="athens",
        path="operations/playbook.md",
        content="# Updated",
        status="published",
        created_by_user_id="admin-1",
        created_at=datetime(2026, 8, 17),
        updated_at=datetime(2026, 8, 17),
    )
    result = SimpleNamespace(scalar_one=lambda: row)
    session = SimpleNamespace(execute=AsyncMock(return_value=result), commit=AsyncMock())
    database = SimpleNamespace(async_session_factory=lambda: _SessionContext(session))
    monkeypatch.setattr(managed_wiki_service, "get_database", AsyncMock(return_value=database))

    page = await managed_wiki_service.upsert_managed_wiki_page(
        provider="external",
        owner_scope_type="account",
        owner_scope_id="athens",
        path="operations/playbook.md",
        content="# Updated",
        status="published",
        actor_user_id="admin-1",
    )

    statement = session.execute.await_args.args[0]
    sql = str(statement.compile(dialect=postgresql.dialect()))
    assert "INSERT INTO managed_wiki_pages" in sql
    assert "ON CONFLICT (provider, owner_scope_type, owner_scope_id, path) DO UPDATE" in sql
    assert "RETURNING managed_wiki_pages" in sql
    assert session.execute.await_count == 1
    session.commit.assert_awaited_once()
    assert page.content == "# Updated"
