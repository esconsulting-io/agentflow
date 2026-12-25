"""Legacy credentials remain retained for review rather than delivered or discarded."""

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa

from agentflow_core.database.connection import get_async_session
from agentflow_core.execution import run_callback_delivery as delivery
from agentflow_core.outbox_service import drain_outbox, enqueue_outbox
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_persisted_plaintext_callback_is_parked_with_exact_pending_evidence(processing_tenant, monkeypatch):
    set_full_context_fixture(None, processing_tenant, canonical_test_user_id("legacy-callback-review"))
    # Every delivery resolves its URL through the SSRF guard first, so an unawaited guard proves nothing was sent.
    transport = AsyncMock()
    monkeypatch.setattr(delivery, "assert_url_fetch_allowed", transport)
    payload = {
        "callback_url": "https://callbacks.example.test/legacy",
        "callback_secret": "disposable-legacy-secret",
        "body": {
            "run_id": str(uuid4()),
            "conversation_id": str(uuid4()),
            "message_id": str(uuid4()),
            "run_status": "completed",
        },
    }
    outbox_id = await enqueue_outbox("deliver_run_callback", payload, apply_inline=False)
    await drain_outbox(limit=1)
    async with get_async_session() as session:
        row = (
            (
                await session.execute(
                    sa.text("""SELECT payload,attempts,last_error,
            next_retry_at='infinity'::timestamptz AS parked FROM persistence_outbox WHERE id=:id"""),
                    {"id": outbox_id},
                )
            )
            .mappings()
            .one()
        )
    assert row["payload"] == payload
    assert row["parked"] is True and row["attempts"] == 1
    assert "operator review" in row["last_error"]
    assert payload["callback_secret"] not in row["last_error"]
    transport.assert_not_awaited()
