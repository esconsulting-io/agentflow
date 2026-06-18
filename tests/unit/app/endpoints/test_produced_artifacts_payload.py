from unittest.mock import AsyncMock

import pytest

from app.endpoints import shared
from framework.database.base import AGENT_TEXT_PART_TYPE, ConversationPartData

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

_CONV_ID = "conv_payload"
_ROOT_CALL_ID = "call_root"
_SUB_CALL_ID = "call_sub"


def _part(*, part_id: str, call_id: str | None, seq: int) -> ConversationPartData:
    return ConversationPartData(
        id=part_id,
        conversation_id=_CONV_ID,
        part_type=AGENT_TEXT_PART_TYPE,
        seq=seq,
        call_id=call_id,
    )


async def test_no_root_call_id_short_circuits_without_db_or_service(monkeypatch):
    get_parts = AsyncMock()
    produced = AsyncMock()
    monkeypatch.setattr(shared.ConversationService, "get_conversation_parts", get_parts)
    monkeypatch.setattr(shared.ArtifactService, "produced_artifacts_for_run", produced)

    assert await shared._produced_artifacts_payload(_CONV_ID, None) == {}
    get_parts.assert_not_awaited()
    produced.assert_not_awaited()


async def test_success_path_gathers_run_call_ids_and_returns_artifacts(monkeypatch):
    parts = [
        _part(part_id="p_root", call_id=_ROOT_CALL_ID, seq=1),
        _part(part_id="p_sub", call_id=_SUB_CALL_ID, seq=2),
        _part(part_id="p_blank", call_id=None, seq=3),
    ]
    descriptors = [{"artifact_id": "art_draft", "artifact_type": "draft_email", "title": "Draft"}]
    get_parts = AsyncMock(return_value=parts)
    produced = AsyncMock(return_value=descriptors)
    monkeypatch.setattr(shared.ConversationService, "get_conversation_parts", get_parts)
    monkeypatch.setattr(shared.ArtifactService, "produced_artifacts_for_run", produced)

    result = await shared._produced_artifacts_payload(_CONV_ID, _ROOT_CALL_ID)

    assert result == {"artifacts": descriptors}
    get_parts.assert_awaited_once_with(_CONV_ID, root_call_id=_ROOT_CALL_ID)
    # The run's calls are its root_call_id plus the distinct call_id of every part,
    # blank part call_ids excluded, passed sorted.
    produced.assert_awaited_once_with(_CONV_ID, sorted({_ROOT_CALL_ID, _SUB_CALL_ID}))


async def test_no_produced_artifacts_omits_the_key(monkeypatch):
    monkeypatch.setattr(
        shared.ConversationService,
        "get_conversation_parts",
        AsyncMock(return_value=[_part(part_id="p_root", call_id=_ROOT_CALL_ID, seq=1)]),
    )
    monkeypatch.setattr(shared.ArtifactService, "produced_artifacts_for_run", AsyncMock(return_value=[]))

    assert await shared._produced_artifacts_payload(_CONV_ID, _ROOT_CALL_ID) == {}


async def test_service_failure_is_swallowed_and_omits_the_key(monkeypatch):
    async def _raise(*_args, **_kwargs):
        raise RuntimeError("artifact store unavailable")

    monkeypatch.setattr(
        shared.ConversationService,
        "get_conversation_parts",
        AsyncMock(return_value=[_part(part_id="p_root", call_id=_ROOT_CALL_ID, seq=1)]),
    )
    monkeypatch.setattr(shared.ArtifactService, "produced_artifacts_for_run", _raise)

    assert await shared._produced_artifacts_payload(_CONV_ID, _ROOT_CALL_ID) == {}
