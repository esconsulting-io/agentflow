from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from pydantic import ValidationError
import pytest

from agentflow_core.artifacts import (
    Artifact,
    artifact_review_markers as artifact_review_markers_module,
    artifact_service,
    artifact_store as artifact_store_module,
    reader as artifact_reader,
    specs as artifact_specs,
    writer as artifact_service_module,
)
from agentflow_core.artifacts.artifact_service import ArtifactService, ArtifactStatePermissionError
from agentflow_core.artifacts.artifact_store import ArtifactStore
from agentflow_core.artifacts.defaults import get_artifact_default
from agentflow_core.artifacts.json_contract import json_values_equal
from agentflow_core.artifacts.plans import (
    PLAN_ARTIFACT_TYPE,
    PLAN_DELTA_CONTENT_PREVIEW_CHARS,
    DraftPlanContent,
    PlanStepNotFoundError,
    UserPlanOpError,
    UserStepUpdate,
    describe_user_plan_step_delta,
)
from agentflow_core.artifacts.specs import ArtifactContentValidationError, ArtifactStateValidationError
from agentflow_core.artifacts.type_names import APPROVAL_ARTIFACT_TYPE
from agentflow_core.artifacts.writer import ArtifactContentPermissionError
from agentflow_core.database import conversation_part_queries
from agentflow_core.database.base import (
    ApprovalArtifactPersistenceProjection,
    ArtifactData,
    ArtifactReviewMarkerProjection,
    DatabaseConfig,
    InternalArtifactPersistenceProjection,
)
from agentflow_core.database.migration_models import ArtifactInstance as ArtifactRow
from agentflow_core.database.postgresql import PostgreSQLSessionPool
from agentflow_core.exceptions import ArtifactActionEventLimitError, OptimisticLockError
from agentflow_core.models.agent_models import PlanOperation, StepStatus
from agentflow_core.models.approval_models import ApprovalRequest, ApprovalStatus

pytestmark = pytest.mark.usefixtures("tenant_a_environment")

# The plan content-edit contract registers when the draft_plan ARTIFACT module
# fires its decorator. Load it through discovery — a direct
# ``import artifacts.draft_plan.ARTIFACT`` would create a second module object
# and trip the duplicate-registration guard when discovery has already run.
get_artifact_default(PLAN_ARTIFACT_TYPE)


_CATALOG_UPDATED_AT = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _review_projection(*, artifact_type: str, projector=None) -> ArtifactReviewMarkerProjection:
    return ArtifactReviewMarkerProjection(
        artifact_type=artifact_type,
        catalog_updated_at=_CATALOG_UPDATED_AT,
        review_resolves_on=frozenset({"sent"}) if projector is not None else frozenset(),
        projector=projector,
    )


def _context_spec(
    *,
    label: str = "Email draft",
    actions: dict[str, str | None] | None = None,
    artifact_type: str = "draft_email",
) -> SimpleNamespace:
    return SimpleNamespace(
        name=artifact_type,
        label=label,
        actions={"sent": "sent_at"} if actions is None else actions,
        requires_review=False,
        is_active=True,
        review_resolves_on=(),
        mdx_source=None,
        summarizer_name=None,
        updated_at=_CATALOG_UPDATED_AT,
    )


def _no_summary(_content: dict[str, Any]) -> dict[str, Any]:
    return {}


def _fake_artifact_catalog(
    monkeypatch: pytest.MonkeyPatch,
    spec_for: Callable[[str], Any],
    *,
    summarizer: Callable[[dict[str, Any]], dict[str, Any]] = _no_summary,
) -> None:
    """Serve artifact types from a fake catalog: the service and review-marker lookups, and the type's summarizer."""

    async def lookup(_db: object, name: str, **_options: object) -> Any:
        return spec_for(name)

    monkeypatch.setattr(artifact_service_module, "get_artifact", lookup)
    monkeypatch.setattr(artifact_review_markers_module, "get_artifact", lookup)
    monkeypatch.setattr(artifact_service_module, "get_summarizer", lambda _name: summarizer)


async def test_load_artifact_context_spec_reads_retired_custom_renderer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog_lookup = AsyncMock(return_value=None)
    monkeypatch.setattr(artifact_service_module, "get_artifact", catalog_lookup)
    db = object()

    result = await artifact_service_module._load_artifact_context_spec(
        db,
        "retired_custom_artifact",
    )

    assert result == (None, None)
    catalog_lookup.assert_awaited_once_with(
        db,
        "retired_custom_artifact",
        include_unavailable=True,
        include_archived=True,
    )


async def test_validate_content_for_persistence_enforces_archived_mdx_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = SimpleNamespace(
        name="archived_custom_artifact",
        mdx_source='@surface custom catalog=basic\n@root\n<Link id="root" label="{{/title}}" href="{{/url}}" />',
        example_data={"title": "Example", "url": "https://example.com"},
    )
    catalog_lookup = AsyncMock(return_value=spec)
    monkeypatch.setattr(artifact_service_module, "get_artifact", catalog_lookup)
    db = object()

    valid = await artifact_service_module._validate_content_for_persistence(
        db,
        "archived_custom_artifact",
        {"title": "Current", "url": "/agent/c"},
        conversation_id="conv_contract",
        previous=None,
    )
    assert valid == {"title": "Current", "url": "/agent/c"}

    with pytest.raises(ArtifactContentValidationError) as exc:
        await artifact_service_module._validate_content_for_persistence(
            db,
            "archived_custom_artifact",
            {"title": "Current"},
            conversation_id="conv_contract",
            previous=None,
        )
    assert "keys must match" in exc.value.errors[0]["msg"]

    with pytest.raises(ArtifactContentValidationError) as exc:
        await artifact_service_module._validate_content_for_persistence(
            db,
            "archived_custom_artifact",
            {"title": "Current", "url": "javascript:alert(1)"},
            conversation_id="conv_contract",
            previous=None,
        )
    assert "Link.href must be HTTPS or a same-origin absolute path" in exc.value.errors[0]["msg"]

    catalog_lookup.assert_awaited_with(
        db,
        "archived_custom_artifact",
        include_unavailable=True,
        include_archived=True,
    )


async def test_create_approval_artifact_uses_explicit_catalogless_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agentflow_core.artifacts import artifact_review_markers as review_markers_module

    db = SimpleNamespace()
    db.create_artifact = AsyncMock(side_effect=lambda artifact, **_kwargs: artifact)
    monkeypatch.setattr(artifact_service_module, "ArtifactReadStore", lambda database: database)
    monkeypatch.setattr(artifact_service, "ArtifactReadStore", lambda database: database)
    monkeypatch.setattr(artifact_service_module, "ArtifactStore", lambda database: database)
    monkeypatch.setattr(artifact_service, "ArtifactStore", lambda database: database)
    monkeypatch.setattr(artifact_service_module, "ConversationGrantStore", lambda owner: owner)
    monkeypatch.setattr(artifact_service, "ConversationGrantStore", lambda owner: owner)
    monkeypatch.setattr(artifact_service_module, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(artifact_service, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(artifact_service_module, "get_artifact", AsyncMock(return_value=None))
    review_catalog_lookup = AsyncMock(return_value=None)
    monkeypatch.setattr(review_markers_module, "get_artifact", review_catalog_lookup)

    created = await ArtifactService.create_approval_artifact(
        ApprovalRequest(
            id="approval_1",
            tool_id="tool_1",
            tool_name="batch_update_records",
            arguments={"object_type": "accounts", "updates": []},
            conversation_id="conv_1",
            user_id="auth0|alice",
            call_id="call_1",
        )
    )

    assert created is not None
    assert created.artifact_type == APPROVAL_ARTIFACT_TYPE
    assert "session_id" not in created.content
    assert created.state["escalated"] is False
    projection = db.create_artifact.await_args.kwargs["review_marker_projection"]
    assert projection == InternalArtifactPersistenceProjection(
        artifact_type=APPROVAL_ARTIFACT_TYPE,
    )
    review_catalog_lookup.assert_not_awaited()


async def test_non_internal_artifact_projection_still_requires_catalog_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agentflow_core.artifacts import artifact_review_markers as review_markers_module

    catalog_lookup = AsyncMock(return_value=None)
    monkeypatch.setattr(review_markers_module, "get_artifact", catalog_lookup)

    with pytest.raises(RuntimeError, match="Artifact type 'missing_type' is missing from the catalog"):
        await ArtifactService._build_review_marker_projection(object(), "missing_type")


async def test_approval_terminal_update_uses_explicit_approval_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = _approval_artifact("approval_1", {})
    database = SimpleNamespace(
        update_artifact_state_if_matches=AsyncMock(return_value=(artifact, artifact.state, True))
    )
    monkeypatch.setattr(artifact_service_module, "ArtifactReadStore", lambda database: database)
    monkeypatch.setattr(artifact_service, "ArtifactReadStore", lambda database: database)
    monkeypatch.setattr(artifact_service_module, "ArtifactStore", lambda database: database)
    monkeypatch.setattr(artifact_service, "ArtifactStore", lambda database: database)
    monkeypatch.setattr(artifact_service_module, "ConversationGrantStore", lambda owner: owner)
    monkeypatch.setattr(artifact_service, "ConversationGrantStore", lambda owner: owner)
    monkeypatch.setattr(artifact_service_module, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(artifact_service, "get_database", AsyncMock(return_value=database))

    updated, matched = await ArtifactService.update_approval_artifact_state_if_pending(
        "approval_1",
        {
            "status": ApprovalStatus.ORPHANED.value,
            "approver": "system",
            "reason": "owner exited",
        },
    )

    assert updated is artifact
    assert matched is True
    args = database.update_artifact_state_if_matches.await_args
    assert args.args[0] == "approval_1"
    assert args.args[1]["status"] == ApprovalStatus.ORPHANED.value
    assert args.args[1]["updated_at"]
    assert args.args[2] == {"status": ApprovalStatus.PENDING.value}
    assert args.kwargs["review_marker_projection"] == ApprovalArtifactPersistenceProjection(
        artifact_type=APPROVAL_ARTIFACT_TYPE,
    )


def _artifact(state: dict[str, Any], artifact_type: str = "draft_email") -> ArtifactData:
    now = datetime.now(timezone.utc)
    return ArtifactData(
        id="art_1",
        conversation_id="conv_1",
        artifact_type=artifact_type,
        content={},
        state=state,
        created_by_part_id="part_1",
        updated_by_part_id=None,
        created_at=now,
        updated_at=now,
    )


def _approval_artifact(artifact_id: str, content: dict[str, Any]) -> ArtifactData:
    now = datetime.now(timezone.utc)
    canonical_content = {
        "tool_id": "gmail.send",
        "tool_name": "send_email",
        "arguments": {},
        "description": None,
        "user_id": "auth0|alice",
        "agent_name": None,
        "call_id": None,
        "timestamp": "2026-07-04T00:00:00+00:00",
        "timeout_seconds": None,
        "expires_at": None,
        **content,
    }
    return ArtifactData(
        id=artifact_id,
        conversation_id="conv_1",
        artifact_type=APPROVAL_ARTIFACT_TYPE,
        content=canonical_content,
        state={"status": "pending", "escalated": False},
        created_by_part_id="part_1",
        updated_by_part_id=None,
        created_at=now,
        updated_at=now,
    )


class _FakeArtifactDatabase:
    def __init__(self, artifact_type: str = "draft_email") -> None:
        self.artifact = _artifact(
            {"concurrent": "keep"},
            artifact_type=artifact_type,
        )
        self.get_calls = 0
        self.update_states: list[dict[str, Any]] = []
        self.system_events: list[dict[str, Any]] = []
        self.verify_calls: list[tuple[str, str, str]] = []

    async def get_artifact(self, artifact_id: str) -> ArtifactData | None:
        self.get_calls += 1
        return self.artifact if artifact_id == self.artifact.id else None

    async def verify_artifact_mutation_access(
        self,
        conversation_id: str,
        artifact_id: str,
        user_id: str,
    ) -> bool:
        self.verify_calls.append((conversation_id, artifact_id, user_id))
        return True

    async def update_artifact_state(
        self,
        artifact_id: str,
        state: dict[str, Any],
        *,
        review_marker_projection: ArtifactReviewMarkerProjection,
    ) -> ArtifactData | None:
        artifact, _previous = await self.update_artifact_state_and_system_events(
            artifact_id,
            state,
            [],
            review_marker_projection=review_marker_projection,
        )
        return artifact

    async def _apply_state_with_events(
        self,
        state: dict[str, Any],
        previous: dict[str, Any],
        system_events: Sequence[dict[str, Any]] = (),
        *,
        system_event_builder=None,
    ) -> ArtifactData:
        self.update_states.append(dict(state))
        self.artifact = _artifact({**previous, **state}, artifact_type=self.artifact.artifact_type)
        if system_event_builder is not None:
            resolved = await system_event_builder(self.artifact, previous)
            self.system_events = [*resolved, *system_events]
        else:
            self.system_events = list(system_events)
        return self.artifact

    async def update_artifact_state_and_system_events(
        self,
        artifact_id: str,
        state: dict[str, Any],
        system_events: Sequence[dict[str, Any]] = (),
        *,
        expected_updated_at: str | None = None,
        system_event_builder=None,
        review_marker_projection: ArtifactReviewMarkerProjection,
    ) -> tuple[ArtifactData | None, dict[str, Any]]:
        previous = dict(self.artifact.state)
        self.artifact = await self._apply_state_with_events(
            state,
            previous,
            system_events,
            system_event_builder=system_event_builder,
        )
        return self.artifact, previous

    async def update_artifact_state_and_system_events_if_matches(
        self,
        artifact_id: str,
        state: dict[str, Any],
        expected_state: dict[str, Any],
        system_events: Sequence[dict[str, Any]] = (),
        *,
        expected_content: dict[str, Any] | None = None,
        expected_updated_at: str | None = None,
        system_event_builder=None,
        review_marker_projection: ArtifactReviewMarkerProjection,
    ) -> tuple[ArtifactData | None, dict[str, Any], bool]:
        previous = dict(self.artifact.state)
        if expected_content is not None and not json_values_equal(self.artifact.content, expected_content):
            return self.artifact, previous, False
        if not all(previous.get(key) == value for key, value in expected_state.items()):
            return self.artifact, previous, False
        self.artifact = await self._apply_state_with_events(
            state,
            previous,
            system_events,
            system_event_builder=system_event_builder,
        )
        return self.artifact, previous, True


def _patch_artifact_service_database(monkeypatch: pytest.MonkeyPatch, db: _FakeArtifactDatabase) -> None:
    async def _get_database() -> _FakeArtifactDatabase:
        return db

    monkeypatch.setattr(artifact_service_module, "ArtifactReadStore", lambda database: database)
    monkeypatch.setattr(artifact_service, "ArtifactReadStore", lambda database: database)
    monkeypatch.setattr(artifact_service_module, "ArtifactStore", lambda database: database)
    monkeypatch.setattr(artifact_service, "ArtifactStore", lambda database: database)
    monkeypatch.setattr(artifact_service_module, "ConversationGrantStore", lambda owner: owner)
    monkeypatch.setattr(artifact_service, "ConversationGrantStore", lambda owner: owner)
    monkeypatch.setattr(artifact_service_module, "get_database", _get_database)
    monkeypatch.setattr(artifact_service, "get_database", _get_database)
    monkeypatch.setattr(artifact_reader, "get_database", _get_database)
    monkeypatch.setattr(artifact_reader, "ArtifactReadStore", lambda database: database)
    _fake_artifact_catalog(monkeypatch, lambda name: _context_spec(label=name, actions={}, artifact_type=name))


async def test_list_approval_requests_surfaces_malformed_approval_artifact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    valid = _approval_artifact(
        "approval_valid",
        {
            "tool_id": "gmail.send",
            "tool_name": "send_email",
            "arguments": {"to": "alex@example.com"},
            "timestamp": "2026-07-04T00:00:00+00:00",
        },
    )
    malformed = _approval_artifact(
        "approval_malformed",
        {
            "tool_name": "send_email",
            "arguments": {},
        },
    )
    malformed.content.pop("tool_id")
    get_artifacts = AsyncMock(return_value=[malformed, valid])
    monkeypatch.setattr(ArtifactService, "get_artifacts_by_type", get_artifacts)

    with pytest.raises(ValueError, match="content fields"):
        await ArtifactService.list_approval_requests(conversation_id="conv_1")

    get_artifacts.assert_awaited_once_with(APPROVAL_ARTIFACT_TYPE, conversation_id="conv_1")


@pytest.mark.parametrize(
    ("content_update", "state_update"),
    [
        ({"tool_id": 42}, {}),
        ({"arguments": ["not", "an", "object"]}, {}),
        ({"timestamp": "2026-07-04T00:00:00"}, {}),
        ({}, {"escalated": "false"}),
    ],
)
def test_approval_request_artifact_rejects_repairable_values(
    content_update: dict[str, Any],
    state_update: dict[str, Any],
) -> None:
    artifact = _approval_artifact("approval_invalid", content_update)
    artifact.state = {**artifact.state, **state_update}

    with pytest.raises((TypeError, ValueError, ValidationError)):
        ArtifactService.approval_request_from_artifact(artifact)


@pytest.mark.parametrize("timeout_seconds", [True, "30", 1, 29, 86401])
def test_approval_request_rejects_invalid_timeout_contract(timeout_seconds: object) -> None:
    with pytest.raises(ValidationError):
        ApprovalRequest(
            tool_id="gmail.send",
            tool_name="send_email",
            arguments={},
            timeout_seconds=timeout_seconds,
        )


def test_approval_request_derives_expiration_after_timeout_validation() -> None:
    timestamp = datetime(2026, 7, 23, tzinfo=timezone.utc)

    timed = ApprovalRequest(
        tool_id="gmail.send",
        tool_name="send_email",
        arguments={},
        timestamp=timestamp,
        timeout_seconds=30,
    )
    untimed = ApprovalRequest(
        tool_id="gmail.send",
        tool_name="send_email",
        arguments={},
        timestamp=timestamp,
    )

    assert timed.expires_at == timestamp + timedelta(seconds=30)
    assert untimed.expires_at is None


async def test_get_approval_response_decodes_exact_terminal_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responded_at = datetime(2026, 7, 23, 12, 30, tzinfo=timezone.utc)
    artifact = _artifact(
        {
            "status": ApprovalStatus.APPROVED.value,
            "approver": "auth0|alice",
            "reason": "Looks good",
            "modified_arguments": {"subject": "Approved"},
            "responded_at": responded_at.isoformat(),
            "response_time_seconds": 12.5,
            "escalated": False,
        },
        artifact_type=APPROVAL_ARTIFACT_TYPE,
    )
    monkeypatch.setattr(ArtifactService, "get_artifact", AsyncMock(return_value=artifact))

    artifact.content = _approval_artifact(
        artifact.id, {"timestamp": (responded_at - timedelta(seconds=12.5)).isoformat()}
    ).content
    response = await ArtifactService.get_approval_response(artifact.id)

    assert response is not None
    assert response.status == ApprovalStatus.APPROVED
    assert response.approver == "auth0|alice"
    assert response.timestamp == responded_at
    assert response.modified_arguments == {"subject": "Approved"}
    assert response.escalated is False
    assert response.response_time_seconds == 12.5


async def test_get_approval_response_returns_none_for_explicit_pending_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = _artifact(
        {"status": ApprovalStatus.PENDING.value},
        artifact_type=APPROVAL_ARTIFACT_TYPE,
    )
    monkeypatch.setattr(ArtifactService, "get_artifact", AsyncMock(return_value=artifact))

    assert await ArtifactService.get_approval_response(artifact.id) is None


@pytest.mark.parametrize(
    "state",
    [
        {},
        {"status": ApprovalStatus.APPROVED.value},
        {
            "status": ApprovalStatus.APPROVED.value,
            "approver": "auth0|alice",
            "reason": None,
            "modified_arguments": None,
            "responded_at": "2026-07-23T12:30:00+00:00",
            "response_time_seconds": None,
            "escalated": "false",
        },
    ],
)
async def test_get_approval_response_rejects_malformed_terminal_state(
    monkeypatch: pytest.MonkeyPatch,
    state: dict[str, Any],
) -> None:
    artifact = _artifact(state, artifact_type=APPROVAL_ARTIFACT_TYPE)
    monkeypatch.setattr(ArtifactService, "get_artifact", AsyncMock(return_value=artifact))

    with pytest.raises((KeyError, TypeError, ValueError, ValidationError)):
        await ArtifactService.get_approval_response(artifact.id)


async def test_artifact_service_state_update_passes_only_delta(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeArtifactDatabase()
    _patch_artifact_service_database(monkeypatch, db)

    await ArtifactService.update_artifact_state("art_1", {"active": True})

    assert db.get_calls == 1
    assert db.update_states == [{"active": True}]


async def test_artifact_service_action_state_records_transition_events(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeArtifactDatabase(artifact_type="draft_email")
    db.artifact = _artifact(
        {"sent": True, "sent_at": "2026-03-29T12:00:00Z"},
        artifact_type="draft_email",
    )
    _patch_artifact_service_database(monkeypatch, db)
    spec = _context_spec()
    _fake_artifact_catalog(monkeypatch, lambda _name: spec, summarizer=lambda _content: {"subject": "Hello"})

    updated = await ArtifactService.update_artifact_state_and_record_action_events(
        "art_1",
        {"sent": False, "sent_at": None},
    )

    assert updated is not None
    assert updated.state["sent"] is False
    assert db.update_states == [{"sent": False, "sent_at": None}]
    assert len(db.system_events) == 1
    event = db.system_events[0]
    assert event["part_id"] == "ctx_action_art_1_sent"
    assert event["extra_metadata"]["trigger_type"] == "artifact_action"
    assert 'action="sent"' in event["content"]
    assert "false" in event["content"]


def test_artifact_action_event_builder_does_not_mutate_summarizer_result() -> None:
    spec = _context_spec()
    artifact = _content_artifact("draft_email", {"subject": "Hello"})
    shared_summary = {"subject": "Hello"}

    events = artifact_service_module._build_artifact_action_events_from_spec(
        spec,
        lambda _content: shared_summary,
        artifact,
        {"sent": False},
        {"sent": True, "sent_at": "2026-03-29T12:00:00Z"},
    )

    assert len(events) == 1
    assert shared_summary == {"subject": "Hello"}
    assert events[0]["part_id"] == "ctx_action_art_1_sent"


def test_replay_summary_lifts_preview_beside_summary_without_mutating_result() -> None:
    spec = _context_spec()
    artifact = _content_artifact("draft_email", {})
    summary = {"title": "Hello", "to": "alice@example.com", "preview": "Hi there"}

    assert json.loads(artifact_service_module._serialize_replay_summary(summary)) == {
        "summary": {"title": "Hello", "to": "alice@example.com"},
        "preview": "Hi there",
    }
    events = artifact_service_module._build_artifact_summary_events_from_spec(
        spec,
        lambda _content: summary,
        artifact,
        {},
        {"sent": True},
    )
    assert '"summary": {"title": "Hello", "to": "alice@example.com"}, "preview": "Hi there"' in events[0]["content"]
    assert summary["preview"] == "Hi there"


def test_replay_summary_without_preview_key_stays_flat() -> None:
    summary = {"title": "Tenant card", "rows": 3}

    assert artifact_service_module._serialize_replay_summary(summary) == json.dumps(summary)


def test_replay_summary_over_cap_falls_back_to_title_stub() -> None:
    oversized = "x" * artifact_service_module._MAX_ARTIFACT_REPLAY_SUMMARY_BYTES

    assert json.loads(artifact_service_module._serialize_replay_summary({"title": "Big", "preview": oversized})) == {
        "title": "Big",
        "summary_omitted": "artifact summary exceeded replay size limit",
    }


async def test_artifact_service_conditional_action_state_records_events_when_state_matches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _FakeArtifactDatabase(artifact_type="draft_email")
    db.artifact = _artifact(
        {"sent": False, "sending": True, "sending_at": "claim_1"},
        artifact_type="draft_email",
    )
    _patch_artifact_service_database(monkeypatch, db)
    spec = _context_spec()
    _fake_artifact_catalog(monkeypatch, lambda _name: spec, summarizer=lambda _content: {"subject": "Hello"})

    artifact, previous, updated = await ArtifactService.update_artifact_state_and_record_action_events_if_matches(
        "art_1",
        {"sent": True, "sent_at": "2026-03-29T12:00:00Z", "sending": False},
        {"sending": True, "sending_at": "claim_1"},
        system_events=(
            {
                "part_id": "ctx_action_art_1_explicit",
                "content": "<system_event>explicit</system_event>",
                "extra_metadata": {"trigger_type": "artifact_action"},
            },
        ),
    )

    assert updated is True
    assert previous["sending_at"] == "claim_1"
    assert artifact is not None
    assert artifact.state["sent"] is True
    assert db.update_states == [{"sent": True, "sent_at": "2026-03-29T12:00:00Z", "sending": False}]
    assert len(db.system_events) == 2
    assert 'action="sent"' in db.system_events[0]["content"]
    assert db.system_events[1]["part_id"] == "ctx_action_art_1_explicit"


async def test_artifact_service_conditional_action_state_returns_recorded_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _FakeArtifactDatabase(artifact_type="draft_email")
    db.artifact = _artifact({"sent": False, "sending": True}, artifact_type="draft_email")
    _patch_artifact_service_database(monkeypatch, db)
    spec = _context_spec()
    _fake_artifact_catalog(monkeypatch, lambda _name: spec, summarizer=lambda _content: {"subject": "Hello"})

    (
        artifact,
        _previous,
        updated,
        action_events,
        _review_marker,
    ) = await ArtifactService.update_artifact_state_and_record_action_events_if_matches_with_events(
        "art_1",
        {"sent": True, "sent_at": "2026-03-29T12:00:00Z", "sending": False},
        {"sending": True},
    )

    assert updated is True
    assert artifact is not None
    assert [event["part_id"] for event in action_events] == ["ctx_action_art_1_sent"]


async def test_artifact_service_conditional_action_state_skips_events_when_state_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _FakeArtifactDatabase(artifact_type="draft_email")
    db.artifact = _artifact(
        {"sent": False, "sending": True, "sending_at": "claim_2"},
        artifact_type="draft_email",
    )
    _patch_artifact_service_database(monkeypatch, db)

    artifact, previous, updated = await ArtifactService.update_artifact_state_and_record_action_events_if_matches(
        "art_1",
        {"sent": True, "sent_at": "2026-03-29T12:00:00Z", "sending": False},
        {"sending": True, "sending_at": "claim_1"},
    )

    assert updated is False
    assert artifact is not None
    assert previous["sending_at"] == "claim_2"
    assert db.update_states == []
    assert db.system_events == []


async def test_artifact_service_action_state_skips_unchanged_action(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeArtifactDatabase(artifact_type="draft_email")
    db.artifact = _artifact(
        {"sent": True, "sent_at": "2026-03-29T12:00:00Z"},
        artifact_type="draft_email",
    )
    _patch_artifact_service_database(monkeypatch, db)
    spec = _context_spec()
    _fake_artifact_catalog(monkeypatch, lambda _name: spec, summarizer=lambda _content: {"subject": "Hello"})

    await ArtifactService.update_artifact_state_and_record_action_events(
        "art_1",
        {"sent": True, "sent_at": "2026-03-29T12:00:00Z", "panel_open": False},
    )

    assert db.update_states == [{"sent": True, "sent_at": "2026-03-29T12:00:00Z", "panel_open": False}]
    assert db.system_events == []


async def test_artifact_service_user_state_update_passes_only_delta_after_access_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _FakeArtifactDatabase(artifact_type="draft_email")
    _patch_artifact_service_database(monkeypatch, db)

    await ArtifactService.update_artifact_state_for_user("art_1", {"active": True}, "user_1")

    assert db.get_calls == 1
    assert db.verify_calls == [("conv_1", "art_1", "user_1")]
    assert db.update_states == [{"active": True}]


async def test_artifact_service_user_state_update_persists_renderer_assignment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _FakeArtifactDatabase(artifact_type="draft_artifact_renderer")
    _patch_artifact_service_database(monkeypatch, db)

    await ArtifactService.update_artifact_state_for_user("art_1", {"assigned": True}, "user_1")

    assert db.update_states == [{"assigned": True}]


@pytest.mark.parametrize(
    ("artifact_type", "state_delta", "forbidden_keys"),
    [
        ("draft_artifact_renderer", {"saved": True}, ["saved"]),
        ("draft_artifact_renderer", {"saved_at": "2026-07-16T12:00:00+00:00"}, ["saved_at"]),
        ("draft_artifact_renderer", {"saved_artifact_id": "artifact-id"}, ["saved_artifact_id"]),
        ("chart", {"display_mode": "panel"}, ["display_mode"]),
        ("draft_email", {"stream_status": "complete"}, ["stream_status"]),
        ("draft_email", {"status_label": "Done"}, ["status_label"]),
        ("draft_email", {"progress_phase": "finalizing"}, ["progress_phase"]),
        ("draft_skill", {"assigned": True}, ["assigned"]),
        ("draft_skill", {"created": True}, ["created"]),
        ("draft_skill", {"created_at": "2026-11-28T12:00:00+00:00"}, ["created_at"]),
        ("draft_skill", {"skill_id": "skill-id"}, ["skill_id"]),
        ("draft_tool", {"assigned": True}, ["assigned"]),
        ("draft_tool", {"created": True}, ["created"]),
        ("draft_tool", {"created_at": "2026-11-28T12:00:00+00:00"}, ["created_at"]),
        ("draft_tool", {"tool_id": "tool-id"}, ["tool_id"]),
    ],
)
async def test_artifact_service_user_state_update_rejects_server_managed_linkage_keys(
    monkeypatch: pytest.MonkeyPatch,
    artifact_type: str,
    state_delta: dict[str, Any],
    forbidden_keys: list[str],
) -> None:
    db = _FakeArtifactDatabase(artifact_type=artifact_type)
    _patch_artifact_service_database(monkeypatch, db)

    with pytest.raises(ArtifactStatePermissionError) as exc_info:
        await ArtifactService.update_artifact_state_for_user("art_1", state_delta, "user_1")

    assert exc_info.value.artifact_type == artifact_type
    assert exc_info.value.forbidden_keys == forbidden_keys
    assert db.verify_calls == [("conv_1", "art_1", "user_1")]
    assert db.update_states == []


async def test_artifact_service_action_state_rejects_non_boolean_transition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _FakeArtifactDatabase(artifact_type="draft_email")
    db.artifact = _artifact({"sent": False}, artifact_type="draft_email")
    _patch_artifact_service_database(monkeypatch, db)
    spec = _context_spec()
    _fake_artifact_catalog(monkeypatch, lambda _name: spec, summarizer=lambda _content: {"subject": "Hello"})

    with pytest.raises(ArtifactStateValidationError) as exc_info:
        await ArtifactService.update_artifact_state_and_record_action_events("art_1", {"sent": "false"})

    assert exc_info.value.type_name == "draft_email"
    assert exc_info.value.errors[0]["loc"] == ("sent",)


class _FakeContentDatabase:
    """Fake DB that records the content actually handed to the persistence layer."""

    def __init__(self, artifact: ArtifactData) -> None:
        self.artifact = artifact
        self.persisted_content: dict[str, Any] | None = None
        self.locked_content: dict[str, Any] | None = None
        self.system_events: list[dict[str, Any]] = []
        self.verify_calls: list[tuple[str, str, str]] = []

    async def get_artifact(self, artifact_id: str) -> ArtifactData | None:
        return self.artifact if artifact_id == self.artifact.id else None

    async def verify_artifact_mutation_access(
        self,
        conversation_id: str,
        artifact_id: str,
        user_id: str,
    ) -> bool:
        self.verify_calls.append((conversation_id, artifact_id, user_id))
        return True

    async def update_artifact_content(
        self,
        artifact_id: str,
        content: dict[str, Any],
        updated_by_part_id: str,
        **kwargs,
    ) -> ArtifactData:
        return await self.update_artifact_content_with_system_events(artifact_id, content, updated_by_part_id, [])

    async def update_artifact_content_with_system_events(
        self,
        artifact_id: str,
        content: dict[str, Any],
        updated_by_part_id: str,
        system_events: Sequence[dict[str, Any]] = (),
        expected_version: int | None = None,
        preserve_content_keys: Sequence[str] = (),
        *,
        expected_updated_at: str | None = None,
        system_event_builder=None,
        review_marker_projection: ArtifactReviewMarkerProjection,
    ) -> ArtifactData:
        current_content = self.locked_content
        if current_content is None:
            current_content = self.artifact.content if isinstance(self.artifact.content, dict) else {}
        if preserve_content_keys:
            preserved_content = {key: current_content[key] for key in preserve_content_keys if key in current_content}
            content = {**content, **preserved_content}
        self.persisted_content = content
        self.artifact = _artifact_with(self.artifact, content=content)
        if system_event_builder is not None:
            self.system_events.extend(await system_event_builder(self.artifact, current_content))
        self.system_events.extend(system_events)
        return self.artifact


def _artifact_with(base: ArtifactData, *, content: dict[str, Any]) -> ArtifactData:
    now = datetime.now(timezone.utc)
    return ArtifactData(
        id=base.id,
        conversation_id=base.conversation_id,
        artifact_type=base.artifact_type,
        content=content,
        state=base.state,
        created_by_part_id=base.created_by_part_id,
        updated_by_part_id=base.updated_by_part_id,
        created_at=now,
        updated_at=now,
    )


def _content_artifact(
    artifact_type: str,
    content: dict[str, Any],
    *,
    state: dict[str, Any] | None = None,
) -> ArtifactData:
    now = datetime.now(timezone.utc)
    return ArtifactData(
        id="art_1",
        conversation_id="conv_1",
        artifact_type=artifact_type,
        content=content,
        state=state or {},
        created_by_part_id="part_1",
        updated_by_part_id=None,
        created_at=now,
        updated_at=now,
    )


_PODCAST_TRANSCRIPT = {
    "hosts": ["Maya", "Noah"],
    "script": [{"speaker": "A", "text": "Hello."}, {"speaker": "B", "text": "Hi."}],
}


async def test_user_content_update_rejects_server_managed_content_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _FakeContentDatabase(
        _content_artifact("podcast_episode", {"title": "Ep 1", "audio_file_id": "att_real"}),
    )
    _patch_artifact_service_database(monkeypatch, db)

    with pytest.raises(ArtifactContentPermissionError) as exc_info:
        await ArtifactService.update_artifact_content_for_user(
            artifact_id="art_1",
            content={"title": "Ep 1", "audio_file_id": "att_hijacked"},
            updated_by_part_id="user_1",
            user_id="user_1",
        )

    assert exc_info.value.forbidden_keys == ["audio_file_id"]
    assert db.verify_calls == [("conv_1", "art_1", "user_1")]
    assert db.persisted_content is None


async def test_user_content_update_preserves_unspecified_server_managed_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _FakeContentDatabase(
        _content_artifact("podcast_episode", {"title": "Ep 1", "audio_file_id": "att_real"}),
    )
    _patch_artifact_service_database(monkeypatch, db)

    await ArtifactService.update_artifact_content_for_user(
        artifact_id="art_1",
        content={"title": "Ep 1 (edited)", **_PODCAST_TRANSCRIPT},
        updated_by_part_id="user_1",
        user_id="user_1",
    )

    assert db.persisted_content is not None
    assert db.verify_calls == [("conv_1", "art_1", "user_1")]
    assert db.persisted_content["title"] == "Ep 1 (edited)"
    assert db.persisted_content["audio_file_id"] == "att_real"


async def test_user_content_update_preserves_locked_server_managed_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _FakeContentDatabase(
        _content_artifact("podcast_episode", {"title": "Ep 1", "audio_file_id": "att_old"}),
    )
    db.locked_content = {"title": "Ep 1", "audio_file_id": "att_regenerated"}
    _patch_artifact_service_database(monkeypatch, db)

    await ArtifactService.update_artifact_content_for_user(
        artifact_id="art_1",
        content={"title": "Ep 1 (edited)", **_PODCAST_TRANSCRIPT},
        updated_by_part_id="user_1",
        user_id="user_1",
    )

    assert db.persisted_content is not None
    assert db.persisted_content["title"] == "Ep 1 (edited)"
    assert db.persisted_content["audio_file_id"] == "att_regenerated"


async def test_user_content_update_validates_against_content_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pydantic import BaseModel

    from agentflow_core.artifacts import specs

    class StrictContent(BaseModel):
        content: str

    monkeypatch.setitem(specs._CONTENT_SCHEMAS, "test_content_validation", StrictContent)

    db = _FakeContentDatabase(_content_artifact("test_content_validation", {"content": "# Body"}))
    _patch_artifact_service_database(monkeypatch, db)

    with pytest.raises(ArtifactContentValidationError):
        await ArtifactService.update_artifact_content_for_user(
            artifact_id="art_1",
            content={"title": "No body"},
            updated_by_part_id="user_1",
            user_id="user_1",
        )

    assert db.persisted_content is None


async def test_user_content_update_canonicalizes_legacy_message_attachment_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pydantic import BaseModel

    from agentflow_core.artifacts import specs
    from agentflow_core.artifacts.message_attachments import MessageAttachmentContent

    class MessageContent(BaseModel):
        subject: str
        body: str
        attachments: list[MessageAttachmentContent] | None = None

    artifact_type = "test_message_attachment_content"
    monkeypatch.setitem(specs._CONTENT_SCHEMAS, artifact_type, MessageContent)
    content = {
        "to": "alice@example.com",
        "subject": "Quarterly update",
        "body": "Original body",
        "attachments": [
            {
                "art_id": "art_report",
                "format": "pdf",
                "file_id": "file-report",
                "name": "report.pdf",
            }
        ],
    }
    db = _FakeContentDatabase(_content_artifact(artifact_type, content))
    _patch_artifact_service_database(monkeypatch, db)

    await ArtifactService.update_artifact_content_for_user(
        artifact_id="art_1",
        content={**content, "body": "Edited body"},
        updated_by_part_id="user_1",
        user_id="user_1",
    )

    assert db.persisted_content is not None
    assert db.persisted_content["body"] == "Edited body"
    assert db.persisted_content["attachments"] == [
        {
            "file_id": "file-report",
            "name": "report.pdf",
            "size": None,
            "type": None,
            "content_type": None,
        }
    ]


class _ScalarResult:
    def __init__(self, artifact: Any) -> None:
        self.artifact = artifact

    def scalar_one_or_none(self) -> Any:
        return self.artifact


class _FakeSession:
    def __init__(self, artifact: Any) -> None:
        self.artifact = artifact
        self.committed = False
        self.statements: list[str] = []

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        return None

    async def execute(self, stmt: object, *args: object, **_kwargs: object) -> _ScalarResult:
        self.statements.append(str(stmt))
        # The catalog-version lock reads the artifact type's catalog ``updated_at``. Every catalog
        # type here is at the version the module's projections were built against; approval
        # requests have no catalog row.
        if "FROM artifacts WHERE name" in str(stmt):
            params = args[0] if args else {}
            assert isinstance(params, dict)
            is_catalog_type = params["artifact_type"] != APPROVAL_ARTIFACT_TYPE
            return _ScalarResult(_CATALOG_UPDATED_AT if is_catalog_type else None)
        return _ScalarResult(self.artifact)

    async def commit(self) -> None:
        self.committed = True

    def wrote_nothing(self) -> bool:
        """No DML ran, so the owned transaction committed (if at all) without a change."""
        return not any(statement.lstrip().startswith(("UPDATE", "INSERT", "DELETE")) for statement in self.statements)

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[None]:
        """``AsyncSession.begin()``: commit on a clean exit; a raise skips the commit (rollback)."""
        yield
        await self.commit()


class _ActionCountResult:
    def __init__(self, *, existing_event: bool = False, event_count: int = 0) -> None:
        self.row = SimpleNamespace(existing_event=existing_event, event_count=event_count)

    def one(self) -> SimpleNamespace:
        return self.row


class _ActionTransaction:
    def __init__(self, session: _ActionSession) -> None:
        self.session = session

    async def __aenter__(self) -> None:
        self.session.transaction_open = True

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.session.transaction_open = False


class _ActionSession:
    def __init__(self, *, existing_event: bool = False, event_count: int = 0) -> None:
        self.count_result = _ActionCountResult(existing_event=existing_event, event_count=event_count)
        self.transaction_open = False

    async def __aenter__(self) -> _ActionSession:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        return None

    def begin(self) -> _ActionTransaction:
        return _ActionTransaction(self)

    async def execute(self, _stmt: object, *_args: object, **_kwargs: object) -> _ActionCountResult:
        assert self.transaction_open is True
        return self.count_result


def _db_artifact(
    *,
    artifact_type: str = "draft_plan",
    content: dict[str, Any] | None = None,
    state: dict[str, Any] | None = None,
) -> ArtifactRow:
    now = datetime.now(timezone.utc)
    return ArtifactRow(
        id="art_1",
        conversation_id="conv_1",
        artifact_type=artifact_type,
        content=content or {},
        state=state or {},
        created_by_part_id="part_1",
        updated_by_part_id=None,
        created_at=now,
        updated_at=now,
        draft_owner_call_id=None,
        draft_publisher_call_id=None,
        draft_of_artifact_id=None,
        draft_base_content_hash=None,
    )


async def test_artifact_action_event_and_review_projection_share_one_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _ActionSession()
    database = PostgreSQLSessionPool(
        DatabaseConfig(database_type="postgresql", connection_string="postgresql://localhost/test")
    )
    database._async_session_factory = lambda: session
    store = ArtifactStore(database)
    db_artifact = _db_artifact(artifact_type="draft_email", state={"stream_status": "complete"})

    def projector(_artifact, existing):
        return existing

    projection = _review_projection(artifact_type="draft_email", projector=projector)
    monkeypatch.setattr(
        store,
        "_lock_artifact_for_review_projection",
        AsyncMock(return_value=(db_artifact, projector)),
    )
    upserted: list[bool] = []

    async def _upsert(project_session, **_kwargs) -> None:
        assert project_session is session
        assert session.transaction_open is True
        upserted.append(True)

    async def _project(project_session, artifact, callback) -> bool:
        assert project_session is session
        assert session.transaction_open is True
        assert artifact.state["sent"] is True
        assert callback is projector
        return True

    monkeypatch.setattr(conversation_part_queries, "upsert_system_event_parts", _upsert)
    monkeypatch.setattr(store, "_project_artifact_review_marker", _project)
    notify = AsyncMock()
    monkeypatch.setattr(artifact_store_module, "notify_conversation_stream_changed", notify)

    created = await store.upsert_artifact_action_and_project_review_marker(
        conversation_id="conv_1",
        system_event={"part_id": "ctx_action_art_1_sent_evt_1"},
        artifact_id="art_1",
        action_name="sent",
        event_limit=200,
        review_marker_projection=projection,
    )

    assert created is True
    assert session.transaction_open is False
    notify.assert_awaited_once_with("conv_1")

    session.count_result = _ActionCountResult(event_count=200)
    with pytest.raises(ArtifactActionEventLimitError):
        await store.upsert_artifact_action_and_project_review_marker(
            conversation_id="conv_1",
            system_event={"part_id": "ctx_action_art_1_sent_evt_201"},
            artifact_id="art_1",
            action_name="sent",
            event_limit=200,
            review_marker_projection=_review_projection(artifact_type="draft_email"),
        )

    assert upserted == [True]
    assert session.transaction_open is False


async def test_postgres_state_update_normalizes_after_locked_merge(monkeypatch: pytest.MonkeyPatch) -> None:
    db_artifact = _db_artifact(
        artifact_type="automation",
        state={"last_operation": "pause", "paused": True, "concurrent": "keep"},
    )
    session = _FakeSession(db_artifact)
    database = PostgreSQLSessionPool(
        DatabaseConfig(database_type="postgresql", connection_string="postgresql://localhost/test")
    )
    database._async_session_factory = lambda: session
    normalize_calls: list[tuple[str, dict[str, Any]]] = []

    def _normalize_artifact_state(type_name: str, state: dict[str, Any]) -> dict[str, Any]:
        normalize_calls.append((type_name, dict(state)))
        return {**state, "normalized": True}

    monkeypatch.setattr(artifact_store_module, "normalize_artifact_state", _normalize_artifact_state)

    artifact, previous = await ArtifactStore(database)._update_artifact_state_locked(
        "art_1",
        {"paused": False},
        review_marker_projection=_review_projection(artifact_type="automation"),
    )

    assert previous == {"last_operation": "pause", "paused": True, "concurrent": "keep"}
    assert normalize_calls == [
        (
            "automation",
            {"last_operation": "pause", "paused": False, "concurrent": "keep"},
        )
    ]
    assert session.committed is True
    assert db_artifact.state == {
        "last_operation": "pause",
        "paused": False,
        "concurrent": "keep",
        "normalized": True,
    }
    assert artifact is not None
    assert artifact.state == db_artifact.state


async def test_postgres_state_action_update_notifies_conversation_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    db_artifact = _db_artifact(state={"sent": False})
    session = _FakeSession(db_artifact)
    database = PostgreSQLSessionPool(
        DatabaseConfig(database_type="postgresql", connection_string="postgresql://localhost/test")
    )
    database._async_session_factory = lambda: session
    upsert = AsyncMock()
    notify = AsyncMock()
    monkeypatch.setattr(conversation_part_queries, "upsert_system_events_or_bump_conversation_activity", upsert)
    monkeypatch.setattr(artifact_store_module, "notify_conversation_stream_changed", notify)

    artifact, previous = await ArtifactStore(database).update_artifact_state_and_system_events(
        "art_1",
        {"sent": True},
        review_marker_projection=_review_projection(artifact_type="draft_plan"),
    )

    assert previous == {"sent": False}
    assert artifact is not None
    assert artifact.state == {"sent": True}
    assert session.committed is True
    upsert.assert_awaited_once()
    notify.assert_awaited_once_with("conv_1")


async def test_postgres_state_update_projects_marker_before_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    db_artifact = _db_artifact(state={"sent": False})
    session = _FakeSession(db_artifact)
    database = PostgreSQLSessionPool(
        DatabaseConfig(database_type="postgresql", connection_string="postgresql://localhost/test")
    )
    database._async_session_factory = lambda: session
    store = ArtifactStore(database)
    monkeypatch.setattr(conversation_part_queries, "upsert_system_events_or_bump_conversation_activity", AsyncMock())

    def projector(_artifact: ArtifactData, _existing):
        raise AssertionError("database projection seam should own invocation")

    async def project_in_transaction(project_session, artifact, callback):
        assert project_session is session
        assert artifact.state == {"sent": True}
        assert callback is projector
        assert session.committed is False
        return True

    monkeypatch.setattr(store, "_project_artifact_review_marker", project_in_transaction)

    await store.update_artifact_state_and_system_events(
        "art_1",
        {"sent": True},
        review_marker_projection=_review_projection(artifact_type="draft_plan", projector=projector),
    )

    assert session.committed is True


async def test_postgres_system_event_only_update_notifies_conversation_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    db_artifact = _db_artifact(state={"sent": True})
    session = _FakeSession(db_artifact)
    database = PostgreSQLSessionPool(
        DatabaseConfig(database_type="postgresql", connection_string="postgresql://localhost/test")
    )
    database._async_session_factory = lambda: session
    upsert = AsyncMock()
    notify = AsyncMock()
    system_events = (
        {
            "part_id": "ctx_action_art_1_sent",
            "content": "<system_events><artifact_action>sent</artifact_action></system_events>",
            "extra_metadata": {"trigger_type": "artifact_action"},
        },
    )
    monkeypatch.setattr(conversation_part_queries, "upsert_system_event_parts", upsert)
    monkeypatch.setattr(artifact_store_module, "notify_conversation_stream_changed", notify)

    artifact, previous = await ArtifactStore(database).update_artifact_state_and_system_events(
        "art_1",
        {"sent": True},
        system_events=system_events,
        review_marker_projection=_review_projection(artifact_type="draft_plan"),
    )

    assert previous == {"sent": True}
    assert artifact is not None
    assert session.committed is True
    upsert.assert_awaited_once()
    notify.assert_awaited_once_with("conv_1")


async def test_postgres_content_update_rejects_missing_expected_version() -> None:
    db_artifact = _db_artifact(
        artifact_type="draft_plan",
        content={"steps": []},
    )
    session = _FakeSession(db_artifact)
    database = PostgreSQLSessionPool(
        DatabaseConfig(database_type="postgresql", connection_string="postgresql://localhost/test")
    )
    database._async_session_factory = lambda: session

    with pytest.raises(ValueError, match="version is None, expected 1"):
        await ArtifactStore(database).update_artifact_content(
            "art_1",
            {"version": 2, "steps": []},
            "part_2",
            expected_version=1,
            review_marker_projection=_review_projection(artifact_type="draft_plan"),
        )

    assert session.committed is False


async def test_postgres_content_merge_preserves_keys_changed_since_base() -> None:
    db_artifact = _db_artifact(
        content={
            "title": "User edited title",
            "html": "",
            "source_summary": None,
            "custom_note": "keep me",
        },
    )
    session = _FakeSession(db_artifact)
    database = PostgreSQLSessionPool(
        DatabaseConfig(database_type="postgresql", connection_string="postgresql://localhost/test")
    )
    database._async_session_factory = lambda: session

    await ArtifactStore(database).update_artifact_content(
        "art_1",
        {"title": "Generated title", "html": "<html></html>", "source_summary": "Generated summary"},
        "part_2",
        merge_content=True,
        merge_content_base={"title": "HTML Canvas", "html": "", "source_summary": None},
        review_marker_projection=_review_projection(artifact_type="draft_plan"),
    )

    assert db_artifact.content == {
        "title": "User edited title",
        "html": "<html></html>",
        "source_summary": "Generated summary",
        "custom_note": "keep me",
    }
    assert session.committed is True


async def test_postgres_content_update_can_skip_parent_conversation_touch(monkeypatch: pytest.MonkeyPatch) -> None:
    db_artifact = _db_artifact(content={"title": "Draft"})
    session = _FakeSession(db_artifact)
    database = PostgreSQLSessionPool(
        DatabaseConfig(database_type="postgresql", connection_string="postgresql://localhost/test")
    )
    database._async_session_factory = lambda: session
    touch_calls: list[str] = []

    async def _bump_conversation_activity_for_artifact(_session: Any, conversation_id: str) -> None:
        touch_calls.append(conversation_id)

    monkeypatch.setattr(
        conversation_part_queries, "bump_conversation_activity_for_artifact", _bump_conversation_activity_for_artifact
    )

    await ArtifactStore(database).update_artifact_content(
        "art_1",
        {"title": "Streaming draft"},
        "part_2",
        bump_conversation_activity=False,
        review_marker_projection=_review_projection(artifact_type="draft_plan"),
    )

    assert db_artifact.content == {"title": "Streaming draft"}
    assert session.committed is True
    assert touch_calls == []


async def test_postgres_content_merge_treats_missing_base_key_as_conflict_with_current_null() -> None:
    db_artifact = _db_artifact(
        content={
            "title": "Podcast",
            "audio_file_id": None,
        },
    )
    session = _FakeSession(db_artifact)
    database = PostgreSQLSessionPool(
        DatabaseConfig(database_type="postgresql", connection_string="postgresql://localhost/test")
    )
    database._async_session_factory = lambda: session

    await ArtifactStore(database).update_artifact_content(
        "art_1",
        {"audio_file_id": "file_generated", "audio_filename": "episode.mp3"},
        "part_2",
        merge_content=True,
        merge_content_base={"title": "Podcast"},
        review_marker_projection=_review_projection(artifact_type="draft_plan"),
    )

    assert db_artifact.content == {
        "title": "Podcast",
        "audio_file_id": None,
        "audio_filename": "episode.mp3",
    }
    assert session.committed is True


async def test_postgres_conditional_state_update_normalizes_after_matched_merge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_artifact = _db_artifact(
        artifact_type="automation",
        state={"last_operation": "pause", "paused": True, "concurrent": "keep"},
    )
    session = _FakeSession(db_artifact)
    database = PostgreSQLSessionPool(
        DatabaseConfig(database_type="postgresql", connection_string="postgresql://localhost/test")
    )
    database._async_session_factory = lambda: session
    normalize_calls: list[tuple[str, dict[str, Any]]] = []

    def _normalize_artifact_state(type_name: str, state: dict[str, Any]) -> dict[str, Any]:
        normalize_calls.append((type_name, dict(state)))
        return {**state, "normalized": True}

    monkeypatch.setattr(artifact_store_module, "normalize_artifact_state", _normalize_artifact_state)

    artifact, previous, updated = await ArtifactStore(database).update_artifact_state_if_matches(
        "art_1",
        {"paused": False},
        {"last_operation": "pause"},
        review_marker_projection=_review_projection(artifact_type="automation"),
    )

    assert previous == {"last_operation": "pause", "paused": True, "concurrent": "keep"}
    assert updated is True
    assert normalize_calls == [
        (
            "automation",
            {"last_operation": "pause", "paused": False, "concurrent": "keep"},
        )
    ]
    assert session.committed is True
    assert db_artifact.state == {
        "last_operation": "pause",
        "paused": False,
        "concurrent": "keep",
        "normalized": True,
    }
    assert artifact is not None
    assert artifact.state == db_artifact.state


async def test_postgres_orphan_transition_projects_marker_before_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_artifact = _db_artifact(
        artifact_type=APPROVAL_ARTIFACT_TYPE,
        state={"status": ApprovalStatus.PENDING.value, "escalated": False},
    )
    session = _FakeSession(db_artifact)
    database = PostgreSQLSessionPool(
        DatabaseConfig(database_type="postgresql", connection_string="postgresql://localhost/test")
    )
    database._async_session_factory = lambda: session
    store = ArtifactStore(database)
    project_orphan = AsyncMock(return_value=True)
    notify = AsyncMock()
    monkeypatch.setattr(store, "_project_terminal_approval_marker", project_orphan)
    monkeypatch.setattr(artifact_store_module, "notify_conversation_stream_changed", notify)
    projection = ApprovalArtifactPersistenceProjection(artifact_type=APPROVAL_ARTIFACT_TYPE)

    artifact, _previous, updated = await store.update_artifact_state_if_matches(
        "art_1",
        {
            "status": ApprovalStatus.ORPHANED.value,
            "reason": "owner exited",
        },
        {"status": ApprovalStatus.PENDING.value},
        review_marker_projection=projection,
    )

    assert updated is True
    assert artifact is not None
    assert artifact.state["status"] == ApprovalStatus.ORPHANED.value
    projected_artifact = project_orphan.await_args.args[1]
    assert projected_artifact.state["status"] == ApprovalStatus.ORPHANED.value
    assert session.committed is True
    notify.assert_awaited_once_with("conv_1")


@pytest.mark.parametrize(
    "status",
    [
        ApprovalStatus.APPROVED,
        ApprovalStatus.DENIED,
        ApprovalStatus.TIMEOUT,
        ApprovalStatus.CANCELLED,
        ApprovalStatus.ORPHANED,
    ],
)
async def test_terminal_approval_resolves_marker_without_waiting_for_the_stream(status) -> None:
    now = datetime.now(timezone.utc)
    marker = SimpleNamespace(
        id="marker_1",
        state="active",
        value={"run_id": "run_1"},
        resolved_at=None,
        updated_at=now,
    )
    run = SimpleNamespace(
        id="run_1",
        status="waiting_for_user",
        completed_at=None,
        updated_at=now,
        error_info=None,
    )

    class _ProjectionSession:
        def __init__(self) -> None:
            self.results = [marker, run]

        async def execute(self, _statement: object) -> _ScalarResult:
            return _ScalarResult(self.results.pop(0))

    artifact = _artifact(
        {
            "status": status.value,
            "reason": "owner exited",
        },
        artifact_type=APPROVAL_ARTIFACT_TYPE,
    )

    changed = await ArtifactStore._project_terminal_approval_marker(
        _ProjectionSession(),  # type: ignore[arg-type]
        artifact,
        ApprovalArtifactPersistenceProjection(artifact_type=APPROVAL_ARTIFACT_TYPE),
    )

    assert changed is True
    assert marker.state == "resolved"
    assert marker.resolved_at is not None
    if status == ApprovalStatus.ORPHANED:
        assert run.status == "failed"
        assert run.completed_at is not None
        assert run.error_info == {
            "error_type": "APPROVAL_ORPHANED",
            "approval_request_id": "art_1",
            "message": "owner exited",
        }
    else:
        assert run.status == "waiting_for_user"
        assert run.completed_at is None


async def test_orphan_projection_resolves_background_marker_without_a_conversation_run() -> None:
    now = datetime.now(timezone.utc)
    marker = SimpleNamespace(
        id="marker_1",
        state="active",
        value={"background": True, "job_id": "job_1"},
        resolved_at=None,
        updated_at=now,
    )

    class _ProjectionSession:
        async def execute(self, _statement: object) -> _ScalarResult:
            return _ScalarResult(marker)

    artifact = _artifact(
        {
            "status": ApprovalStatus.ORPHANED.value,
            "reason": "owner exited",
        },
        artifact_type=APPROVAL_ARTIFACT_TYPE,
    )

    changed = await ArtifactStore._project_terminal_approval_marker(
        _ProjectionSession(),  # type: ignore[arg-type]
        artifact,
        ApprovalArtifactPersistenceProjection(artifact_type=APPROVAL_ARTIFACT_TYPE),
    )

    assert changed is True
    assert marker.state == "resolved"
    assert marker.resolved_at is not None


@pytest.mark.parametrize(
    "marker_value, message",
    [
        ({"background": False, "job_id": "job_1"}, "invalid background contract"),
        ({"background": True, "job_id": "job_1", "run_id": None}, "must not include run_id"),
    ],
)
async def test_orphan_projection_rejects_malformed_background_marker_contract(
    marker_value: dict[str, Any],
    message: str,
) -> None:
    marker = SimpleNamespace(
        id="marker_1",
        state="active",
        value=marker_value,
        resolved_at=None,
        updated_at=datetime.now(timezone.utc),
    )

    class _ProjectionSession:
        async def execute(self, _statement: object) -> _ScalarResult:
            return _ScalarResult(marker)

    artifact = _artifact(
        {
            "status": ApprovalStatus.ORPHANED.value,
            "reason": "owner exited",
        },
        artifact_type=APPROVAL_ARTIFACT_TYPE,
    )

    with pytest.raises(ValueError, match=message):
        await ArtifactStore._project_terminal_approval_marker(
            _ProjectionSession(),  # type: ignore[arg-type]
            artifact,
            ApprovalArtifactPersistenceProjection(artifact_type=APPROVAL_ARTIFACT_TYPE),
        )


async def test_postgres_conditional_state_update_rejects_changed_reviewed_content() -> None:
    db_artifact = _db_artifact(
        artifact_type="crm_change",
        content={"record_id": "acct-2"},
        state={"applying": False},
    )
    session = _FakeSession(db_artifact)
    database = PostgreSQLSessionPool(
        DatabaseConfig(database_type="postgresql", connection_string="postgresql://localhost/test")
    )
    database._async_session_factory = lambda: session

    artifact, previous, updated = await ArtifactStore(database).update_artifact_state_if_matches(
        "art_1",
        {"applying": True},
        {"applying": False},
        expected_content={"record_id": "acct-1"},
        review_marker_projection=_review_projection(artifact_type="crm_change"),
    )

    assert updated is False
    assert previous == {"applying": False}
    assert artifact is not None
    assert artifact.content == {"record_id": "acct-2"}
    assert db_artifact.state == {"applying": False}
    assert session.wrote_nothing()


async def test_postgres_conditional_state_update_uses_strict_json_identity() -> None:
    db_artifact = _db_artifact(
        artifact_type="crm_change",
        content={"old_value": True},
        state={"applying": False},
    )
    session = _FakeSession(db_artifact)
    database = PostgreSQLSessionPool(
        DatabaseConfig(database_type="postgresql", connection_string="postgresql://localhost/test")
    )
    database._async_session_factory = lambda: session

    artifact, previous, updated = await ArtifactStore(database).update_artifact_state_if_matches(
        "art_1",
        {"applying": True},
        {"applying": False},
        expected_content={"old_value": 1},
        review_marker_projection=_review_projection(artifact_type="crm_change"),
    )

    assert artifact is not None
    assert previous == {"applying": False}
    assert updated is False
    assert session.wrote_nothing()


async def test_postgres_conditional_state_update_uses_strict_state_identity() -> None:
    db_artifact = _db_artifact(
        artifact_type="crm_change",
        content={"record_id": "acct-1"},
        state={"applying": 1},
    )
    session = _FakeSession(db_artifact)
    database = PostgreSQLSessionPool(
        DatabaseConfig(database_type="postgresql", connection_string="postgresql://localhost/test")
    )
    database._async_session_factory = lambda: session

    artifact, previous, updated = await ArtifactStore(database).update_artifact_state_if_matches(
        "art_1",
        {"applying": False},
        {"applying": True},
        expected_content={"record_id": "acct-1"},
        review_marker_projection=_review_projection(artifact_type="crm_change"),
    )

    assert artifact is not None
    assert previous == {"applying": 1}
    assert updated is False
    assert session.wrote_nothing()


async def test_postgres_content_update_appends_explicit_system_events_to_builder_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_artifact = _db_artifact(content={"version": 1}, state={"status": "draft"})
    session = _FakeSession(db_artifact)
    database = PostgreSQLSessionPool(
        DatabaseConfig(database_type="postgresql", connection_string="postgresql://localhost/test")
    )
    database._async_session_factory = lambda: session
    builder_event = {"part_id": "ctx_summary", "content": "<system_event>summary</system_event>"}
    explicit_event = {"part_id": "ctx_explicit", "content": "<system_event>explicit</system_event>"}
    recorded_events: list[dict[str, Any]] = []

    async def _record_events(
        _session: _FakeSession,
        *,
        conversation_id: str,
        system_events: Sequence[dict[str, Any]],
    ) -> None:
        assert conversation_id == "conv_1"
        recorded_events.extend(system_events)

    async def _builder(
        updated_artifact: ArtifactData,
        previous_content: dict[str, Any],
    ) -> list[dict[str, Any]]:
        assert updated_artifact.content == {"version": 2}
        assert previous_content == {"version": 1}
        return [builder_event]

    monkeypatch.setattr(conversation_part_queries, "upsert_system_events_or_bump_conversation_activity", _record_events)

    await ArtifactStore(database).update_artifact_content_with_system_events(
        "art_1",
        {"version": 2},
        "part_2",
        system_events=(explicit_event,),
        system_event_builder=_builder,
        review_marker_projection=_review_projection(artifact_type="draft_plan"),
    )

    assert recorded_events == [builder_event, explicit_event]
    assert session.committed is True


async def test_postgres_content_update_preserves_keys_from_locked_row(monkeypatch: pytest.MonkeyPatch) -> None:
    db_artifact = _db_artifact(content={"title": "Ep 1", "audio_file_id": "att_locked"})
    session = _FakeSession(db_artifact)
    database = PostgreSQLSessionPool(
        DatabaseConfig(database_type="postgresql", connection_string="postgresql://localhost/test")
    )
    database._async_session_factory = lambda: session

    async def _record_events(
        _session: _FakeSession,
        *,
        conversation_id: str,
        system_events: Sequence[dict[str, Any]],
    ) -> None:
        assert conversation_id == "conv_1"
        assert list(system_events) == []

    monkeypatch.setattr(conversation_part_queries, "upsert_system_events_or_bump_conversation_activity", _record_events)

    await ArtifactStore(database).update_artifact_content_with_system_events(
        "art_1",
        {"title": "Ep 1 (edited)", "audio_file_id": "att_stale"},
        "part_2",
        preserve_content_keys=("audio_file_id",),
        review_marker_projection=_review_projection(artifact_type="draft_plan"),
    )

    assert db_artifact.content == {"title": "Ep 1 (edited)", "audio_file_id": "att_locked"}
    assert session.committed is True


async def test_postgres_content_state_update_appends_explicit_system_events_to_builder_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_artifact = _db_artifact(content={"version": 1}, state={"status": "draft"})
    session = _FakeSession(db_artifact)
    database = PostgreSQLSessionPool(
        DatabaseConfig(database_type="postgresql", connection_string="postgresql://localhost/test")
    )
    database._async_session_factory = lambda: session
    builder_event = {"part_id": "ctx_summary", "content": "<system_event>summary</system_event>"}
    explicit_event = {"part_id": "ctx_explicit", "content": "<system_event>explicit</system_event>"}
    recorded_events: list[dict[str, Any]] = []

    async def _record_events(
        _session: _FakeSession,
        *,
        conversation_id: str,
        system_events: Sequence[dict[str, Any]],
    ) -> None:
        assert conversation_id == "conv_1"
        recorded_events.extend(system_events)

    async def _builder(updated_artifact: ArtifactData) -> list[dict[str, Any]]:
        assert updated_artifact.content == {"version": 2}
        assert updated_artifact.state["status"] == "published"
        return [builder_event]

    monkeypatch.setattr(artifact_store_module, "normalize_artifact_state", lambda _type_name, state: state)
    monkeypatch.setattr(conversation_part_queries, "upsert_system_events_or_bump_conversation_activity", _record_events)

    await ArtifactStore(database).update_artifact_content_state_with_system_events(
        "art_1",
        {"version": 2},
        {"status": "published"},
        "part_2",
        system_events=(explicit_event,),
        system_event_builder=_builder,
        review_marker_projection=_review_projection(artifact_type="draft_plan"),
    )

    assert recorded_events == [builder_event, explicit_event]
    assert session.committed is True


async def test_authored_revision_checks_managed_fields_against_the_locked_snapshot(monkeypatch):
    current = ArtifactData(
        id="art_1",
        conversation_id="conv_1",
        artifact_type="custom_revision",
        content={"title": "Before", "server_id": "old"},
        state={},
    )
    locked = ArtifactData(
        id=current.id,
        conversation_id=current.conversation_id,
        artifact_type=current.artifact_type,
        content={"title": "Before", "server_id": "new"},
        state={},
    )

    async def persist(_id, _content, _state, _part, **kwargs):
        assert kwargs["expected_content_hash"] == "0" * 64
        return kwargs["content_transformer"](locked)

    db = SimpleNamespace(
        get_artifact=AsyncMock(return_value=current), update_artifact_content_state_with_system_events=persist
    )
    monkeypatch.setattr(artifact_service_module, "ArtifactReadStore", lambda database: database)
    monkeypatch.setattr(artifact_service, "ArtifactReadStore", lambda database: database)
    monkeypatch.setattr(artifact_service_module, "ArtifactStore", lambda database: database)
    monkeypatch.setattr(artifact_service, "ArtifactStore", lambda database: database)
    monkeypatch.setattr(artifact_service_module, "ConversationGrantStore", lambda owner: owner)
    monkeypatch.setattr(artifact_service, "ConversationGrantStore", lambda owner: owner)
    monkeypatch.setattr(artifact_service_module, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(artifact_service, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(artifact_service_module, "artifact_server_managed_content_keys", lambda _type: {"server_id"})
    _fake_artifact_catalog(monkeypatch, lambda name: _context_spec(artifact_type=name, actions={}))
    with pytest.raises(ArtifactContentPermissionError):
        await ArtifactService.update_artifact_content_state_with_context(
            current.id,
            {"title": "After", "server_id": "old"},
            {},
            "part_revision",
            expected_content_hash="0" * 64,
        )


def _plan_step(step_id: str, content: str, status: str, order: int) -> dict[str, Any]:
    return {"id": step_id, "content": content, "status": status, "order": order}


def _plan_content(steps: list[dict[str, Any]], *, title: str = "Research the account") -> dict[str, Any]:
    return {
        "version": 1,
        "title": title,
        "steps": steps,
    }


def test_describe_plan_delta_reports_removed_added_and_status_change() -> None:
    old_steps = [
        _plan_step("step_1", "Gather ARR", "completed", 0),
        _plan_step("step_3", "Propose three tiers", "pending", 1),
        _plan_step("step_5", "Summarize metrics", "completed", 2),
    ]
    new_steps = [
        _plan_step("step_1", "Gather ARR", "completed", 0),
        _plan_step("step_4", "Compare vendors", "pending", 1),
        _plan_step("step_5", "Summarize metrics", "in_progress", 2),
    ]

    delta = describe_user_plan_step_delta(old_steps, new_steps)

    assert delta == (
        'The user made the following updates to the plan: removed step_3 ("Propose three tiers"); '
        'added step_4 ("Compare vendors", pending); '
        "changed step_5 status completed→in_progress. Follow the revised plan."
    )


def test_describe_plan_delta_reports_content_edit_and_truncates_long_bodies() -> None:
    long_old = "Draft " + "x" * 200
    long_new = "Rewrite " + "y" * 200
    old_steps = [_plan_step("step_1", long_old, "pending", 0)]
    new_steps = [_plan_step("step_1", long_new, "pending", 0)]

    delta = describe_user_plan_step_delta(old_steps, new_steps)

    assert delta is not None
    assert "changed step_1 text" in delta
    assert "…" in delta
    # Each preview is capped at the configured width (ellipsis replaces the last char).
    assert long_old[: PLAN_DELTA_CONTENT_PREVIEW_CHARS - 1] in delta
    assert long_new[: PLAN_DELTA_CONTENT_PREVIEW_CHARS - 1] in delta
    assert long_old not in delta


def test_describe_plan_delta_collapses_preview_whitespace() -> None:
    old_steps = [_plan_step("step_1", "Draft\n\n  the summary", "pending", 0)]
    new_steps = [_plan_step("step_1", "Rewrite\t the summary", "pending", 0)]

    delta = describe_user_plan_step_delta(old_steps, new_steps)

    assert delta is not None
    assert 'changed step_1 text "Draft the summary"→"Rewrite the summary"' in delta


def test_describe_plan_delta_reports_reordered_existing_steps() -> None:
    old_steps = [
        _plan_step("step_1", "Gather ARR", "completed", 0),
        _plan_step("step_2", "Draft summary", "pending", 1),
        _plan_step("step_3", "Review findings", "pending", 2),
    ]
    new_steps = [
        _plan_step("step_3", "Review findings", "pending", 0),
        _plan_step("step_1", "Gather ARR", "completed", 1),
        _plan_step("step_2", "Draft summary", "pending", 2),
    ]

    delta = describe_user_plan_step_delta(old_steps, new_steps)

    assert delta == (
        "The user made the following updates to the plan: reordered existing steps to step_3, step_1, step_2. "
        "Follow the revised plan."
    )


def test_describe_plan_delta_returns_none_when_steps_unchanged() -> None:
    steps = [
        _plan_step("step_1", "Gather ARR", "completed", 0),
        _plan_step("step_2", "Draft summary", "in_progress", 1),
    ]

    assert describe_user_plan_step_delta(steps, [dict(step) for step in steps]) is None


def test_describe_plan_delta_returns_none_for_malformed_steps() -> None:
    valid = [_plan_step("step_1", "Gather ARR", "completed", 0)]
    # A user edit persisted through an unschema'd path can carry a step missing
    # required keys; the delta must skip rather than raise on field access.
    malformed = [{"content": "Gather ARR", "status": "completed", "order": 0}]

    assert describe_user_plan_step_delta(malformed, valid) is None
    assert describe_user_plan_step_delta(valid, malformed) is None
    assert describe_user_plan_step_delta([{"id": "step_1"}], ["not-a-dict"]) is None


def _patch_plan_context_spec(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_artifact_catalog(monkeypatch, lambda _name: _context_spec(label="Plan", artifact_type=PLAN_ARTIFACT_TYPE))
    monkeypatch.setitem(artifact_specs._CONTENT_SCHEMAS, PLAN_ARTIFACT_TYPE, DraftPlanContent)


async def test_user_plan_edit_writes_attributed_action_event(monkeypatch: pytest.MonkeyPatch) -> None:
    original = _plan_content(
        [
            _plan_step("step_1", "Gather ARR", "completed", 0),
            _plan_step("step_2", "Draft summary", "pending", 1),
        ]
    )
    db = _FakeContentDatabase(_content_artifact("draft_plan", original))
    _patch_artifact_service_database(monkeypatch, db)
    _patch_plan_context_spec(monkeypatch)

    edited = _plan_content([_plan_step("step_1", "Gather ARR", "completed", 0)])
    await ArtifactService.update_artifact_content_for_user(
        artifact_id="art_1",
        content=edited,
        updated_by_part_id="user_1",
        user_id="user_1",
    )

    assert len(db.system_events) == 1
    event = db.system_events[0]
    assert event["part_id"].startswith("ctx_action_art_1_user_edited_")
    assert event["extra_metadata"]["trigger_type"] == "artifact_action"
    assert 'action="user_edited"' in event["content"]
    assert 'removed step_2 ("Draft summary")' in event["content"]
    assert "Follow the revised plan." in event["content"]


async def test_user_plan_edit_diffs_from_locked_content(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeContentDatabase(
        _content_artifact(
            "draft_plan",
            _plan_content(
                [
                    _plan_step("step_1", "Gather ARR", "completed", 0),
                    _plan_step("step_2", "Stale step", "pending", 1),
                ]
            ),
        )
    )
    db.locked_content = _plan_content(
        [
            _plan_step("step_1", "Gather ARR", "completed", 0),
            _plan_step("step_3", "Concurrent step", "pending", 1),
        ]
    )
    _patch_artifact_service_database(monkeypatch, db)
    _patch_plan_context_spec(monkeypatch)

    await ArtifactService.update_artifact_content_for_user(
        artifact_id="art_1",
        content=_plan_content([_plan_step("step_1", "Gather ARR", "completed", 0)]),
        updated_by_part_id="user_1",
        user_id="user_1",
    )

    assert len(db.system_events) == 1
    assert 'removed step_3 ("Concurrent step")' in db.system_events[0]["content"]
    assert "Stale step" not in db.system_events[0]["content"]


async def test_two_user_plan_edits_write_two_distinct_parts(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeContentDatabase(
        _content_artifact(
            "draft_plan",
            _plan_content(
                [
                    _plan_step("step_1", "Gather ARR", "pending", 0),
                    _plan_step("step_2", "Draft summary", "pending", 1),
                ]
            ),
        )
    )
    _patch_artifact_service_database(monkeypatch, db)
    _patch_plan_context_spec(monkeypatch)

    await ArtifactService.update_artifact_content_for_user(
        artifact_id="art_1",
        content=_plan_content(
            [
                _plan_step("step_1", "Gather ARR", "in_progress", 0),
                _plan_step("step_2", "Draft summary", "pending", 1),
            ]
        ),
        updated_by_part_id="user_1",
        user_id="user_1",
    )
    await ArtifactService.update_artifact_content_for_user(
        artifact_id="art_1",
        content=_plan_content([_plan_step("step_1", "Gather ARR", "in_progress", 0)]),
        updated_by_part_id="user_1",
        user_id="user_1",
    )

    assert len(db.system_events) == 2
    assert db.system_events[0]["part_id"] != db.system_events[1]["part_id"]
    assert "changed step_1 status pending→in_progress" in db.system_events[0]["content"]
    assert 'removed step_2 ("Draft summary")' in db.system_events[1]["content"]


async def test_user_plan_edit_without_step_change_writes_no_event(monkeypatch: pytest.MonkeyPatch) -> None:
    steps = [_plan_step("step_1", "Gather ARR", "pending", 0)]
    db = _FakeContentDatabase(_content_artifact("draft_plan", _plan_content(steps, title="Old title")))
    _patch_artifact_service_database(monkeypatch, db)
    _patch_plan_context_spec(monkeypatch)

    await ArtifactService.update_artifact_content_for_user(
        artifact_id="art_1",
        content=_plan_content([dict(step) for step in steps], title="New title"),
        updated_by_part_id="user_1",
        user_id="user_1",
    )

    assert db.system_events == []


async def test_user_plan_edit_rejects_non_list_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeContentDatabase(
        _content_artifact("draft_plan", _plan_content([_plan_step("step_1", "Gather ARR", "pending", 0)]))
    )
    _patch_artifact_service_database(monkeypatch, db)
    _patch_plan_context_spec(monkeypatch)

    with pytest.raises(ArtifactContentValidationError):
        await ArtifactService.update_artifact_content_for_user(
            artifact_id="art_1",
            content={"version": 2, "title": "Research the account"},
            updated_by_part_id="user_1",
            user_id="user_1",
        )

    assert db.persisted_content is None
    assert db.system_events == []


async def test_user_plan_edit_rejects_unexpected_step_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    original = _plan_content([_plan_step("step_1", "Gather ARR", "pending", 0)])
    db = _FakeContentDatabase(_content_artifact("draft_plan", original))
    _patch_artifact_service_database(monkeypatch, db)
    _patch_plan_context_spec(monkeypatch)
    edited_step = {**_plan_step("step_1", "Gather ARR", "completed", 0), "metadata": {"source": "user"}}

    with pytest.raises(ArtifactContentValidationError):
        await ArtifactService.update_artifact_content_for_user(
            artifact_id="art_1",
            content=_plan_content([edited_step]),
            updated_by_part_id="user_1",
            user_id="user_1",
        )

    assert db.persisted_content is None
    assert db.system_events == []


async def test_non_plan_content_edit_writes_no_event(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeContentDatabase(_content_artifact("podcast_episode", {"title": "Ep 1"}))
    _patch_artifact_service_database(monkeypatch, db)
    _patch_plan_context_spec(monkeypatch)

    await ArtifactService.update_artifact_content_for_user(
        artifact_id="art_1",
        content={"title": "Ep 1 (edited)", **_PODCAST_TRANSCRIPT},
        updated_by_part_id="user_1",
        user_id="user_1",
    )

    assert db.system_events == []


class _ConflictOncePlanDatabase:
    """Fake DB whose first persist raises a lock conflict after a concurrent write lands.

    Models a non-overlapping race: between the user's read and write, the agent completes
    a different step. The user's ops must re-apply to that fresh state, not 409.
    """

    def __init__(self, artifact: ArtifactData) -> None:
        self.artifact = artifact
        self.persist_attempts = 0
        self.persisted_content: dict[str, Any] | None = None
        self.system_events: list[dict[str, Any]] = []

    async def get_artifact(self, artifact_id: str) -> ArtifactData | None:
        return self.artifact if artifact_id == self.artifact.id else None

    async def verify_artifact_mutation_access(
        self,
        conversation_id: str,
        artifact_id: str,
        user_id: str,
    ) -> bool:
        return True

    async def update_artifact_content_with_system_events(
        self,
        artifact_id: str,
        content: dict[str, Any],
        updated_by_part_id: str,
        system_events: Sequence[dict[str, Any]] = (),
        expected_version: int | None = None,
        preserve_content_keys: Sequence[str] = (),
        *,
        expected_updated_at: str | None = None,
        system_event_builder=None,
        review_marker_projection: ArtifactReviewMarkerProjection,
    ) -> ArtifactData:
        self.persist_attempts += 1
        current_content = self.artifact.content if isinstance(self.artifact.content, dict) else {}
        if self.persist_attempts == 1:
            concurrent_steps = [dict(step) for step in self.artifact.content["steps"]]
            concurrent_steps[0]["status"] = "completed"
            concurrent = {
                **self.artifact.content,
                "version": self.artifact.content["version"] + 1,
                "steps": concurrent_steps,
            }
            self.artifact = _artifact_with(self.artifact, content=concurrent)
            raise OptimisticLockError("Optimistic lock failed: expected 1, found 2")
        self.persisted_content = content
        self.artifact = _artifact_with(self.artifact, content=content)
        if system_event_builder is not None:
            self.system_events.extend(await system_event_builder(self.artifact, current_content))
        self.system_events.extend(system_events)
        return self.artifact


async def test_apply_plan_ops_persists_bumps_version_and_emits_event(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeContentDatabase(
        _content_artifact(
            "draft_plan",
            _plan_content(
                [
                    _plan_step("step_1", "Gather ARR", "pending", 0),
                    _plan_step("step_2", "Draft summary", "pending", 1),
                ]
            ),
        )
    )
    _patch_artifact_service_database(monkeypatch, db)
    _patch_plan_context_spec(monkeypatch)

    updated = await ArtifactService.apply_plan_ops_for_user(
        artifact_id="art_1",
        updates=[UserStepUpdate(operation=PlanOperation.SET_STATUS, step_id="step_2", status=StepStatus.IN_PROGRESS)],
        updated_by_part_id="user_1",
        user_id="user_1",
    )

    assert updated is not None
    assert db.persisted_content is not None
    assert db.persisted_content["version"] == 2
    assert {s["id"]: s["status"] for s in db.persisted_content["steps"]} == {
        "step_1": "pending",
        "step_2": "in_progress",
    }
    assert len(db.system_events) == 1
    assert 'action="user_edited"' in db.system_events[0]["content"]
    assert "changed step_2 status pending→in_progress" in db.system_events[0]["content"]
    assert "Follow the revised plan." in db.system_events[0]["content"]


async def test_apply_plan_ops_reuses_atomic_diff_event_for_reorder(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeContentDatabase(
        _content_artifact(
            "draft_plan",
            _plan_content(
                [
                    _plan_step("step_1", "Gather ARR", "pending", 0),
                    _plan_step("step_2", "Draft summary", "pending", 1),
                ]
            ),
        )
    )
    _patch_artifact_service_database(monkeypatch, db)
    _patch_plan_context_spec(monkeypatch)

    await ArtifactService.apply_plan_ops_for_user(
        artifact_id="art_1",
        updates=[UserStepUpdate(operation=PlanOperation.MOVE_STEP, step_id="step_1", new_index=1)],
        updated_by_part_id="user_1",
        user_id="user_1",
    )

    assert db.persisted_content is not None
    assert [s["id"] for s in db.persisted_content["steps"]] == ["step_2", "step_1"]
    assert len(db.system_events) == 1
    assert "reordered existing steps to step_2, step_1" in db.system_events[0]["content"]


async def test_apply_plan_ops_retries_and_merges_fresh_state(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _ConflictOncePlanDatabase(
        _content_artifact(
            "draft_plan",
            _plan_content(
                [
                    _plan_step("step_1", "Gather ARR", "pending", 0),
                    _plan_step("step_2", "Draft summary", "pending", 1),
                ]
            ),
        )
    )
    _patch_artifact_service_database(monkeypatch, db)
    _patch_plan_context_spec(monkeypatch)

    updated = await ArtifactService.apply_plan_ops_for_user(
        artifact_id="art_1",
        updates=[UserStepUpdate(operation=PlanOperation.SET_STATUS, step_id="step_2", status=StepStatus.IN_PROGRESS)],
        updated_by_part_id="user_1",
        user_id="user_1",
    )

    assert updated is not None
    assert db.persist_attempts == 2
    assert db.persisted_content is not None
    # The agent's concurrent completion of step_1 survives; the user's step_2 op also lands.
    assert {s["id"]: s["status"] for s in db.persisted_content["steps"]} == {
        "step_1": "completed",
        "step_2": "in_progress",
    }
    assert db.persisted_content["version"] == 3
    assert len(db.system_events) == 1
    assert "changed step_2 status pending→in_progress" in db.system_events[0]["content"]


async def test_apply_plan_ops_deleted_target_raises_step_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeContentDatabase(
        _content_artifact("draft_plan", _plan_content([_plan_step("step_1", "Gather ARR", "pending", 0)]))
    )
    _patch_artifact_service_database(monkeypatch, db)
    _patch_plan_context_spec(monkeypatch)

    with pytest.raises(PlanStepNotFoundError, match="step_9 not found"):
        await ArtifactService.apply_plan_ops_for_user(
            artifact_id="art_1",
            updates=[UserStepUpdate(operation=PlanOperation.SET_STATUS, step_id="step_9", status=StepStatus.COMPLETED)],
            updated_by_part_id="user_1",
            user_id="user_1",
        )


async def test_apply_plan_ops_rejects_non_plan_artifact(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeContentDatabase(_content_artifact("podcast_episode", {"title": "Ep 1"}))
    _patch_artifact_service_database(monkeypatch, db)

    with pytest.raises(UserPlanOpError, match="only supported for draft_plan"):
        await ArtifactService.apply_plan_ops_for_user(
            artifact_id="art_1",
            updates=[UserStepUpdate(operation=PlanOperation.SET_STATUS, step_id="step_1", status=StepStatus.COMPLETED)],
            updated_by_part_id="user_1",
            user_id="user_1",
        )


async def test_apply_plan_ops_returns_plain_validation_message(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeContentDatabase(_content_artifact("draft_plan", _plan_content([])))
    _patch_artifact_service_database(monkeypatch, db)

    with pytest.raises(UserPlanOpError) as exc_info:
        await ArtifactService.apply_plan_ops_for_user(
            artifact_id="art_1",
            updates=[UserStepUpdate(operation=PlanOperation.ADD_STEP, step_content="   ")],
            updated_by_part_id="user_1",
            user_id="user_1",
        )

    assert str(exc_info.value) == "step_content is required for add_step operation"


async def test_apply_plan_ops_returns_none_without_access(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeContentDatabase(
        _content_artifact("draft_plan", _plan_content([_plan_step("step_1", "Gather ARR", "pending", 0)]))
    )
    db.verify_artifact_mutation_access = AsyncMock(return_value=False)  # type: ignore[method-assign]
    _patch_artifact_service_database(monkeypatch, db)

    updated = await ArtifactService.apply_plan_ops_for_user(
        artifact_id="art_1",
        updates=[UserStepUpdate(operation=PlanOperation.SET_STATUS, step_id="step_1", status=StepStatus.COMPLETED)],
        updated_by_part_id="user_1",
        user_id="user_1",
    )

    assert updated is None
    assert db.system_events == []


async def test_apply_plan_ops_checks_access_before_artifact_type(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeContentDatabase(_content_artifact("podcast_episode", {"title": "Ep 1"}))
    db.verify_artifact_mutation_access = AsyncMock(return_value=False)  # type: ignore[method-assign]
    _patch_artifact_service_database(monkeypatch, db)

    updated = await ArtifactService.apply_plan_ops_for_user(
        artifact_id="art_1",
        updates=[UserStepUpdate(operation=PlanOperation.ADD_STEP, step_content="Gather ARR")],
        updated_by_part_id="user_1",
        user_id="user_1",
    )

    assert updated is None


async def test_user_custom_edit_validates_and_locks_the_same_catalog_snapshot(monkeypatch):
    """A second catalog read cannot silently replace the schema used to validate an edit."""
    content = {"cards": [{"id": "one", "title": "Exact card", "column": "todo"}]}
    db = _FakeContentDatabase(_content_artifact("custom_board_snapshot", content))
    source = (
        '@surface board catalog=basic\n@root\n<Kanban id="board" label="Delivery" '
        'columns=\'[{"id":"todo","title":"To do"},{"id":"done","title":"Done"}]\' rows="{{/cards}}" />'
    )
    spec = Artifact(
        id="c7d39a6c-473c-40a6-9bea-c646a9d0f737",
        name="custom_board_snapshot",
        description="Owned snapshot board",
        label="Board",
        icon="ui-card",
        body="",
        default_status="Draft",
        in_progress_status="",
        mdx_source=source,
        example_data=content,
        updated_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    changed = replace(spec, updated_at=spec.updated_at + timedelta(seconds=1))
    lookup = AsyncMock(side_effect=[spec, changed])
    persist = AsyncMock(wraps=db.update_artifact_content_with_system_events)
    monkeypatch.setattr(artifact_service_module, "ArtifactReadStore", lambda database: database)
    monkeypatch.setattr(artifact_service, "ArtifactReadStore", lambda database: database)
    monkeypatch.setattr(artifact_service_module, "ArtifactStore", lambda database: database)
    monkeypatch.setattr(artifact_service, "ArtifactStore", lambda database: database)
    monkeypatch.setattr(artifact_service_module, "ConversationGrantStore", lambda owner: owner)
    monkeypatch.setattr(artifact_service, "ConversationGrantStore", lambda owner: owner)
    monkeypatch.setattr(artifact_service_module, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(artifact_service, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(artifact_service_module, "get_artifact", lookup)
    monkeypatch.setattr(db, "update_artifact_content_with_system_events", persist)
    await ArtifactService.update_artifact_content_for_user(
        "art_1", content, "user_1", "user_1", expected_updated_at=db.artifact.updated_at.isoformat()
    )
    assert lookup.await_count == 1
    assert persist.await_args.kwargs["review_marker_projection"].catalog_updated_at == spec.updated_at
    assert db.persisted_content == content
