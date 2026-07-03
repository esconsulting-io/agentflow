from __future__ import annotations

from typing import Any

import pytest

from framework.knowledge.system_kbs import SYSTEM_KB_SPECS, SystemKBSpec, sync_system_kbs, system_kb


class _Result:
    def __init__(self, *, rowcount: int = 0) -> None:
        self.rowcount = rowcount

    def fetchall(self) -> list[Any]:
        return []

    def fetchone(self) -> Any | None:
        return None


class _Session:
    def __init__(self) -> None:
        self.executed: list[tuple[str, dict[str, Any] | None]] = []

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> _Result:
        self.executed.append((str(statement), params))
        return _Result(rowcount=1)

    async def scalar(self, statement: Any, params: dict[str, Any] | None = None) -> str:
        self.executed.append((str(statement), params))
        return "11111111-1111-1111-1111-111111111111"

    async def commit(self) -> None:
        return None


class _DB:
    def __init__(self) -> None:
        self.session = _Session()

    def async_session_factory(self) -> _Session:
        return self.session


@pytest.mark.parametrize(
    ("tags", "error_type", "expected"),
    [
        ("sales", TypeError, "tags must be a list"),
        (["sales", "sales"], ValueError, "duplicate value 'sales'"),
        ([" sales"], ValueError, "cannot contain leading or trailing whitespace"),
        ([""], ValueError, "cannot be blank"),
    ],
)
def test_system_kb_rejects_repaired_tags(tags: object, error_type: type[Exception], expected: str) -> None:
    with pytest.raises(error_type, match=expected):
        system_kb(
            id="11111111-2222-3333-4444-555555555555",
            name="Invalid Tags",
            description="Invalid tags",
            agents=["MainAgent"],
            tags=tags,  # type: ignore[arg-type]
        )


def test_system_kb_preserves_exact_tags() -> None:
    try:
        system_kb(
            id="11111111-2222-3333-4444-555555555555",
            name="Exact Tags",
            description="Exact tags",
            agents=["MainAgent"],
            tags=["sales", "playbook"],
        )

        assert SYSTEM_KB_SPECS["Exact Tags"].config["tags"] == ["sales", "playbook"]
    finally:
        SYSTEM_KB_SPECS.pop("Exact Tags", None)


@pytest.mark.asyncio
async def test_sync_system_kbs_prunes_uuid_agent_ids_with_text_cast():
    db = _DB()
    spec = SystemKBSpec(
        id="22222222-2222-2222-2222-222222222222",
        name="Playbook",
        description="Shared playbook",
        agents=("MainAgent",),
        is_public=True,
        source_path=None,
        config={},
    )

    await sync_system_kbs(db, specs=[spec])

    prune_statements = [
        statement
        for statement, params in db.session.executed
        if params and params.get("desired_agent_ids") == ["11111111-1111-1111-1111-111111111111"]
    ]
    assert prune_statements
    assert "akb.agent_id::text = ANY(CAST(:desired_agent_ids AS text[]))" in prune_statements[0]


@pytest.mark.asyncio
async def test_sync_system_kbs_deactivates_removed_managed_kbs():
    db = _DB()
    spec = SystemKBSpec(
        id="22222222-2222-2222-2222-222222222222",
        name="Playbook",
        description="Shared playbook",
        agents=("MainAgent",),
        is_public=True,
        source_path=None,
        config={},
    )

    stats = await sync_system_kbs(db, specs=[spec])

    stale_kb_statements = [
        statement
        for statement, params in db.session.executed
        if params and params.get("active_spec_ids") == [spec.id] and "UPDATE knowledge_bases" in statement
    ]
    assert stale_kb_statements
    assert "managed_by" in stale_kb_statements[0]
    assert stats["kbs_deactivated"] == 1
