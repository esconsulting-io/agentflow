"""Database boundary fakes for admitted root memory checkpoint tests."""

from contextlib import asynccontextmanager
from typing import Any

from framework.services.conversation_service import ConversationService


def install_root_checkpoint_boundary(
    monkeypatch: Any,
    store: dict[str, dict[str, Any]],
    *,
    mock_agent_writer_fence: bool = False,
) -> None:
    """Replace PostgreSQL source capture/CAS while retaining live root admission."""
    from framework.execution.root_turn_authority import current_root_turn
    from framework.services.response_write_fences import WriterIssuer

    class _Result:
        def scalar_one(self) -> str:
            return "scope-partition"

    class _Session:
        async def execute(self, *_args, **_kwargs):  # noqa: ANN002, ANN003
            return _Result()

        @asynccontextmanager
        async def begin(self):
            yield self

        async def commit(self) -> None:
            return None

    @asynccontextmanager
    async def _scope(_session):  # noqa: ANN001
        yield _Session()

    async def _capture(_session, target):  # noqa: ANN001
        lease = current_root_turn()
        if lease is None:
            from framework.execution.root_turn_authority import RootTurnAuthorityLost

            raise RootTurnAuthorityLost("Test source capture requires admitted root-turn ownership")
        lease.check()
        assert lease.run_id is not None
        assert lease.root_call_id == target.root_call_id
        assert lease.authority.conversation_id == target.conversation_id
        return WriterIssuer(
            tenant_name=lease.authority.tenant_name,
            conversation_id=lease.authority.conversation_id,
            run_id=lease.run_id,
            actor_id="test-user",
            response_root_call_id=lease.root_call_id,
            owner_id=lease.authority.owner_id,
            generation=lease.authority.generation,
            attempt_id=lease.authority.attempt_id,
            target=target,
        )

    async def _compare_and_set(**kwargs):  # noqa: ANN003
        checkpoint = kwargs["checkpoint"]
        current = store.get(kwargs["conversation_id"])
        expected = kwargs["expected_checkpoint"]
        if expected is not None and current != expected:
            return "checkpoint_conflict"
        store[kwargs["conversation_id"]] = checkpoint
        return "checkpoint_written"

    monkeypatch.setattr("framework.agents.conversation_memory.tenant_session_scope", _scope)
    monkeypatch.setattr("framework.services.response_write_fences.capture_current_writer_in_session", _capture)
    if mock_agent_writer_fence:
        monkeypatch.setattr("framework.agents.agent.tenant_write_scope", _scope)

        async def _capture_fence(*_args, **_kwargs):  # noqa: ANN002, ANN003
            return None

        monkeypatch.setattr(
            "framework.services.response_write_fences.fence_generated_writer_in_session",
            _capture_fence,
        )
    monkeypatch.setattr(
        ConversationService,
        "compare_and_set_root_memory_checkpoint_source",
        staticmethod(_compare_and_set),
    )
