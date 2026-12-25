"""Focused Lab evidence reads cannot include later user turns."""

import pytest
from sqlalchemy import text

from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_async_session

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.usefixtures("processing_tenant")]


async def test_evidence_sequence_ceiling_excludes_later_turns_and_keeps_focused_answer():
    async with get_async_session() as session:
        await session.execute(
            text(
                "INSERT INTO conversations(id,owner_user_id,origin_type) VALUES ('evidence-source','owner','user_chat')"
            )
        )
        await session.execute(
            text("""
            INSERT INTO conversation_parts(id,conversation_id,seq,part_type,content)
            VALUES ('prompt','evidence-source',0,'user','Original prompt'),
                   ('answer','evidence-source',1,'agent_text','Original answer'),
                   ('later','evidence-source',2,'user','Later correction')
        """)
        )
        await session.commit()
    parts = await ConversationService.get_conversation_parts("evidence-source", max_seq=1)
    assert [(part.id, part.content) for part in parts] == [("prompt", "Original prompt"), ("answer", "Original answer")]
