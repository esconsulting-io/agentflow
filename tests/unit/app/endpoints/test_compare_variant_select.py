"""Coverage for durable compare-variant selection.

Selection has to survive a reload: both chat clients previously dropped losing
variants from local state only, leaving them in ``conversation_parts`` to
reappear later. These tests pin the group-resolution rules the endpoint relies
on — the part that can silently discard the wrong rows if it drifts.

Database-level cascade behaviour is covered by the integration suite; this layer
runs without ``DATABASE_URL``.
"""

from __future__ import annotations

from collections.abc import Sequence
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
import pytest

from app.endpoints import conversations
from app.endpoints.execution import _compare_variant_root_call_id
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.services.conversation_service import (
    COMPARE_VARIANT_ROOT_CALL_ID_SEPARATOR,
    ConversationService,
)
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.utils.real_data_factory import RealTestDataFactory

CONVERSATION_ID = RealTestDataFactory.create_unique_id("compare-conversation")
USER_ID = canonical_test_user_id(f"auth0|{RealTestDataFactory.create_unique_id('compare-selector')}")
TENANT = "syncly"
BASE_ROOT_CALL_ID = "agent_compare_root"


def _user() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(user_id=USER_ID, tenant_name=TENANT)


def test_variant_handles_share_one_resolvable_base():
    """The id the endpoint parses is the id the fan-out produced."""
    base = "agent_397500f5"
    handles = [_compare_variant_root_call_id(base, index) for index in range(3)]

    assert handles == [base, f"{base}__v1", f"{base}__v2"]
    for handle in handles:
        assert handle.split(COMPARE_VARIANT_ROOT_CALL_ID_SEPARATOR, 1)[0] == base


@pytest.mark.asyncio
async def test_group_lookup_resolves_the_base_from_any_member():
    """Selecting variant 2 must still find variant 0 and 1."""
    listed: dict[str, object] = {}

    async def fake_list(*, conversation_id, base_root_call_id, variant_separator):
        listed.update(base=base_root_call_id, separator=variant_separator)
        return ["agent_root", "agent_root__v1", "agent_root__v2"]

    db = AsyncMock()
    db.list_conversation_root_call_ids_with_prefix = fake_list
    with patch("framework.services.conversation_service.get_database", AsyncMock(return_value=db)):
        members = await ConversationService.list_compare_variant_root_call_ids(
            conversation_id="conv_x",
            root_call_id="agent_root__v2",
        )

    assert listed["base"] == "agent_root"
    assert members == ["agent_root", "agent_root__v1", "agent_root__v2"]


@pytest.mark.asyncio
async def test_replacing_no_variants_is_a_no_op():
    """A single-variant group leaves nothing to discard and must not touch the DB."""
    db = AsyncMock()
    with patch("framework.services.conversation_service.get_database", AsyncMock(return_value=db)):
        replaced = await ConversationService.mark_parts_replaced_by_root_call_ids("conv_x", [])

    assert replaced == 0
    db.mark_conversation_parts_replaced_by_root_call_ids.assert_not_awaited()


@pytest.mark.asyncio
async def test_discarded_variant_artifacts_are_superseded():
    """A rejected variant must not leave live artifact rows behind."""
    db = AsyncMock()
    db.mark_conversation_parts_replaced_by_root_call_ids = AsyncMock(
        return_value=[("part_a", "call_a"), ("part_b", None)]
    )
    supersede = AsyncMock()
    with (
        patch("framework.services.conversation_service.get_database", AsyncMock(return_value=db)),
        patch.object(ConversationService, "_supersede_replaced_part_artifacts", supersede),
    ):
        replaced = await ConversationService.mark_parts_replaced_by_root_call_ids("conv_x", ["agent_root__v1"])

    assert replaced == 2
    supersede.assert_awaited_once()
    _conversation_id, part_ids, call_ids = supersede.await_args.args
    assert part_ids == {"part_a", "part_b"}
    # ``None`` call_ids (user/system rows) carry no artifacts and must not be passed through.
    assert call_ids == {"call_a"}


class _FakeCompareVariantRuns:
    """The losing variants as the select endpoint can observe them.

    Models the only property that matters for durability: a root execution that
    is still alive keeps inserting ``replaced_at IS NULL`` rows, so any replace
    pass that runs while it lives leaves a fresh active row behind — the row
    that reappears on reload. Cancelling is what stops the inserts, and a run
    only goes inactive once it has been asked to stop and has wound down.
    """

    def __init__(self, root_call_ids: Sequence[str], *, waits_until_settled: int = 1) -> None:
        self.active = dict.fromkeys(root_call_ids, True)
        self.cancel_requested = dict.fromkeys(root_call_ids, False)
        self.active_rows = dict.fromkeys(root_call_ids, 1)
        self._waits_remaining = dict.fromkeys(root_call_ids, waits_until_settled)
        self.cancelled_with: list[tuple[str, str | None, str | None]] = []
        self.replaced_with: list[list[str]] = []
        self.events: list[str] = []

    async def cancel_call(self, call_id: str, *, tenant: str | None = None, user_id: str | None = None) -> bool:
        self.events.append(f"cancel:{call_id}")
        self.cancelled_with.append((call_id, tenant, user_id))
        if not self.active.get(call_id, False):
            return False
        self.cancel_requested[call_id] = True
        return True

    async def wait_for_call_inactive(self, call_id: str, *, timeout: float, poll_interval: float) -> bool:
        self.events.append(f"wait:{call_id}")
        if not self.active.get(call_id, False):
            return True
        if not self.cancel_requested[call_id]:
            return False
        self._waits_remaining[call_id] -= 1
        if self._waits_remaining[call_id] <= 0:
            self.active[call_id] = False
        return not self.active[call_id]

    async def mark_parts_replaced_by_root_call_ids(self, conversation_id: str, root_call_ids: Sequence[str]) -> int:
        self.events.append("replace")
        self.replaced_with.append(list(root_call_ids))
        replaced = 0
        for root_call_id in root_call_ids:
            replaced += self.active_rows[root_call_id]
            # A run the UPDATE did not stop writes rows its snapshot never saw.
            self.active_rows[root_call_id] = 1 if self.active[root_call_id] else 0
        return replaced


def _install_compare_variant_world(
    monkeypatch: pytest.MonkeyPatch,
    *,
    group: Sequence[str],
    runs: _FakeCompareVariantRuns,
) -> None:
    monkeypatch.setattr(conversations, "require_conversation_access", AsyncMock(return_value=None))
    monkeypatch.setattr(
        conversations.ConversationService,
        "get_conversation",
        AsyncMock(return_value=SimpleNamespace(origin_type=None, metadata={})),
    )
    monkeypatch.setattr(
        conversations.ConversationService,
        "list_compare_variant_root_call_ids",
        AsyncMock(return_value=list(group)),
    )
    monkeypatch.setattr(conversations, "cancel_call", runs.cancel_call)
    monkeypatch.setattr(conversations, "wait_for_call_inactive", runs.wait_for_call_inactive)
    monkeypatch.setattr(
        conversations.ConversationService,
        "mark_parts_replaced_by_root_call_ids",
        runs.mark_parts_replaced_by_root_call_ids,
    )


@pytest.mark.asyncio
async def test_selection_stops_if_authorized_conversation_disappears(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Do not select variants after the access check loses the conversation row."""
    monkeypatch.setattr(conversations, "require_conversation_access", AsyncMock(return_value=None))
    get_conversation = AsyncMock(return_value=None)
    monkeypatch.setattr(conversations.ConversationService, "get_conversation", get_conversation)
    list_variants = AsyncMock()
    monkeypatch.setattr(conversations.ConversationService, "list_compare_variant_root_call_ids", list_variants)

    with pytest.raises(HTTPException) as exc_info:
        await conversations.select_compare_variant(
            payload=conversations.CompareVariantSelectRequest(root_call_id=BASE_ROOT_CALL_ID),
            conversation_id=CONVERSATION_ID,
            current_user=_user(),
        )

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == f"Conversation {CONVERSATION_ID} not found"
    list_variants.assert_not_awaited()


async def test_selecting_mid_stream_cancels_losers_before_replacing_their_parts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Picking early is the point, so the losers are usually still streaming.

    Without the cancel, every row the loser writes after the UPDATE stays active
    and comes back on reload — the bug this endpoint exists to fix.
    """
    kept = BASE_ROOT_CALL_ID
    loser = f"{BASE_ROOT_CALL_ID}__v1"
    runs = _FakeCompareVariantRuns([loser])
    _install_compare_variant_world(monkeypatch, group=[kept, loser], runs=runs)

    response = await conversations.select_compare_variant(
        payload=conversations.CompareVariantSelectRequest(root_call_id=kept),
        conversation_id=CONVERSATION_ID,
        current_user=_user(),
    )

    assert response.discarded_root_call_ids == [loser]
    assert runs.active_rows[loser] == 0
    assert runs.cancelled_with == [(loser, TENANT, USER_ID)]
    assert runs.events.index(f"cancel:{loser}") < runs.events.index("replace")
    assert response.parts_replaced == 1


async def test_selecting_mid_stream_sweeps_rows_an_unsettled_loser_wrote_after_the_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A loser that outlives the first settle window still gets swept."""
    kept = BASE_ROOT_CALL_ID
    loser = f"{BASE_ROOT_CALL_ID}__v1"
    runs = _FakeCompareVariantRuns([loser], waits_until_settled=2)
    _install_compare_variant_world(monkeypatch, group=[kept, loser], runs=runs)

    response = await conversations.select_compare_variant(
        payload=conversations.CompareVariantSelectRequest(root_call_id=kept),
        conversation_id=CONVERSATION_ID,
        current_user=_user(),
    )

    assert runs.active_rows[loser] == 0
    assert runs.replaced_with == [[loser], [loser]]
    # The row the loser inserted around the first UPDATE is counted by the sweep.
    assert response.parts_replaced == 2


async def test_selection_never_cancels_the_kept_variant(monkeypatch: pytest.MonkeyPatch) -> None:
    """The winner keeps streaming; only its siblings are stopped."""
    variants = [BASE_ROOT_CALL_ID, f"{BASE_ROOT_CALL_ID}__v1", f"{BASE_ROOT_CALL_ID}__v2"]
    kept = variants[1]
    runs = _FakeCompareVariantRuns([variants[0], variants[2]])
    _install_compare_variant_world(monkeypatch, group=variants, runs=runs)

    response = await conversations.select_compare_variant(
        payload=conversations.CompareVariantSelectRequest(root_call_id=kept),
        conversation_id=CONVERSATION_ID,
        current_user=_user(),
    )

    assert response.kept_root_call_id == kept
    assert [call_id for call_id, _tenant, _user_id in runs.cancelled_with] == [variants[0], variants[2]]
    assert runs.replaced_with == [[variants[0], variants[2]]]


async def test_selecting_after_the_losers_finished_skips_the_settle_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A handle the registry no longer knows has already stopped writing."""
    kept = BASE_ROOT_CALL_ID
    loser = f"{BASE_ROOT_CALL_ID}__v1"
    runs = _FakeCompareVariantRuns([loser])
    runs.active[loser] = False
    _install_compare_variant_world(monkeypatch, group=[kept, loser], runs=runs)

    response = await conversations.select_compare_variant(
        payload=conversations.CompareVariantSelectRequest(root_call_id=kept),
        conversation_id=CONVERSATION_ID,
        current_user=_user(),
    )

    assert runs.events == [f"cancel:{loser}", "replace"]
    assert response.parts_replaced == 1
