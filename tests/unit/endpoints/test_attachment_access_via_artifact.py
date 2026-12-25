from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest

from agentflow_core.app.endpoints import attachment_access
from agentflow_core.database.base import ArtifactData
from agentflow_core.identity.principal import AuthenticatedPrincipal
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.asyncio]

FILE_AUDIO_ID = "77777777-7777-4777-8777-777777777777"
FILE_MISSING_ID = "88888888-8888-4888-8888-888888888888"
FILE_DIFFERENT_ID = "99999999-9999-4999-8999-999999999999"
FILE_ATTACHMENT_ONE_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
FILE_ATTACHMENT_TWO_ID = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"


def _user(
    *,
    user_id: str = canonical_test_user_id("auth0|owner"),
    principal_type: str = "user",
    scopes: list[str] | None = None,
) -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=user_id,
        email="owner@example.com",
        tenant_name="contoso",
        principal_type=principal_type,  # type: ignore[arg-type]
        token_scopes=scopes or [],
    )


def _artifact(
    *,
    artifact_id: str = "art_1",
    conversation_id: str = "conv_1",
    content: dict | None = None,
) -> ArtifactData:
    now = datetime.now(timezone.utc)
    return ArtifactData(
        id=artifact_id,
        conversation_id=conversation_id,
        artifact_type="podcast_episode",
        content=content if content is not None else {"audio_file_id": FILE_AUDIO_ID},
        state={},
        created_at=now,
        updated_at=now,
    )


@pytest.fixture
def mock_artifact_service(monkeypatch: pytest.MonkeyPatch) -> dict:
    state: dict = {"artifact": None}

    async def _get_artifact(artifact_id: str) -> ArtifactData | None:  # noqa: ARG001
        return state["artifact"]

    monkeypatch.setattr(attachment_access.ArtifactService, "get_artifact", _get_artifact)
    return state


@pytest.fixture
def mock_get_metadata(monkeypatch: pytest.MonkeyPatch) -> dict:
    state: dict = {
        "metadata": {
            "file_id": FILE_AUDIO_ID,
            "original_name": "ep1.mp3",
            "conversation_id": "conv_1",
            "s3_key": "k",
        }
    }

    async def _get(file_id: str, tenant: str) -> dict | None:  # noqa: ARG001
        return state["metadata"]

    monkeypatch.setattr(attachment_access, "get_attachment_metadata", _get)
    return state


@pytest.fixture
def mock_require_conversation_access(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str | None]]:
    calls: list[tuple[str, str | None]] = []

    async def _require(conversation_id: str, user_id: str) -> None:
        calls.append((conversation_id, user_id))

    monkeypatch.setattr(attachment_access, "require_conversation_access", _require)
    return calls


async def test_happy_path_returns_metadata(
    mock_artifact_service: dict,
    mock_get_metadata: dict,
    mock_require_conversation_access: list,
) -> None:
    mock_artifact_service["artifact"] = _artifact(content={"audio_file_id": FILE_AUDIO_ID})

    metadata = await attachment_access.require_attachment_access_via_artifact(
        file_id=FILE_AUDIO_ID,
        artifact_id="art_1",
        current_user=_user(),
    )

    assert metadata == mock_get_metadata["metadata"]
    assert mock_require_conversation_access == [("conv_1", canonical_test_user_id("auth0|owner"))]


async def test_tenant_admin_shortcut_skips_artifact_check(
    mock_artifact_service: dict,
    mock_get_metadata: dict,
    mock_require_conversation_access: list,
) -> None:
    # Artifact set to None — admin shortcut must not consult it.
    mock_artifact_service["artifact"] = None

    metadata = await attachment_access.require_attachment_access_via_artifact(
        file_id=FILE_AUDIO_ID,
        artifact_id="art_1",
        current_user=_user(
            user_id="machine-admin",
            principal_type="machine",
            scopes=["agentflow:admin"],
        ),
    )

    assert metadata == mock_get_metadata["metadata"]
    # Conversation access path must not run for admins.
    assert mock_require_conversation_access == []


async def test_tenant_admin_with_missing_attachment_returns_404(
    mock_artifact_service: dict,
    mock_get_metadata: dict,
    mock_require_conversation_access: list,  # noqa: ARG001
) -> None:
    mock_artifact_service["artifact"] = None
    mock_get_metadata["metadata"] = None

    with pytest.raises(HTTPException) as exc_info:
        await attachment_access.require_attachment_access_via_artifact(
            file_id=FILE_MISSING_ID,
            artifact_id="art_1",
            current_user=_user(
                user_id="machine-admin",
                principal_type="machine",
                scopes=["agentflow:admin"],
            ),
        )

    assert exc_info.value.status_code == 404


async def test_padded_file_id_rejected_before_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    artifact_lookup = AsyncMock(side_effect=AssertionError("artifact lookup should not run"))
    metadata_lookup = AsyncMock(side_effect=AssertionError("metadata lookup should not run"))
    monkeypatch.setattr(attachment_access.ArtifactService, "get_artifact", artifact_lookup)
    monkeypatch.setattr(attachment_access, "get_attachment_metadata", metadata_lookup)

    with pytest.raises(HTTPException) as exc_info:
        await attachment_access.require_attachment_access_via_artifact(
            file_id=f" {FILE_AUDIO_ID} ",
            artifact_id="art_1",
            current_user=_user(),
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "file_id cannot contain surrounding whitespace"
    artifact_lookup.assert_not_awaited()
    metadata_lookup.assert_not_awaited()


async def test_padded_artifact_id_rejected_before_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    artifact_lookup = AsyncMock(side_effect=AssertionError("artifact lookup should not run"))
    metadata_lookup = AsyncMock(side_effect=AssertionError("metadata lookup should not run"))
    monkeypatch.setattr(attachment_access.ArtifactService, "get_artifact", artifact_lookup)
    monkeypatch.setattr(attachment_access, "get_attachment_metadata", metadata_lookup)

    with pytest.raises(HTTPException) as exc_info:
        await attachment_access.require_attachment_access_via_artifact(
            file_id=FILE_AUDIO_ID,
            artifact_id=" art_1 ",
            current_user=_user(),
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "artifact_id cannot contain surrounding whitespace"
    artifact_lookup.assert_not_awaited()
    metadata_lookup.assert_not_awaited()


async def test_artifact_missing_returns_403(
    mock_artifact_service: dict,
    mock_get_metadata: dict,  # noqa: ARG001
    mock_require_conversation_access: list,
) -> None:
    mock_artifact_service["artifact"] = None

    with pytest.raises(HTTPException) as exc_info:
        await attachment_access.require_attachment_access_via_artifact(
            file_id=FILE_AUDIO_ID,
            artifact_id="art_missing",
            current_user=_user(),
        )

    assert exc_info.value.status_code == 403
    assert mock_require_conversation_access == []


async def test_file_id_not_referenced_by_artifact_returns_403(
    mock_artifact_service: dict,
    mock_get_metadata: dict,  # noqa: ARG001
    mock_require_conversation_access: list,
) -> None:
    mock_artifact_service["artifact"] = _artifact(content={"audio_file_id": FILE_DIFFERENT_ID})

    with pytest.raises(HTTPException) as exc_info:
        await attachment_access.require_attachment_access_via_artifact(
            file_id=FILE_AUDIO_ID,
            artifact_id="art_1",
            current_user=_user(),
        )

    assert exc_info.value.status_code == 403
    assert mock_require_conversation_access == []


async def test_artifact_with_empty_conversation_id_returns_403(
    mock_artifact_service: dict,
    mock_get_metadata: dict,  # noqa: ARG001
    mock_require_conversation_access: list,
) -> None:
    mock_artifact_service["artifact"] = _artifact(conversation_id="   ")

    with pytest.raises(HTTPException) as exc_info:
        await attachment_access.require_attachment_access_via_artifact(
            file_id=FILE_AUDIO_ID,
            artifact_id="art_1",
            current_user=_user(),
        )

    assert exc_info.value.status_code == 403
    assert mock_require_conversation_access == []


async def test_conversation_access_denied_403_remapped(
    mock_artifact_service: dict,
    mock_get_metadata: dict,  # noqa: ARG001
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_artifact_service["artifact"] = _artifact()

    async def _deny(conversation_id: str, user_id: str) -> None:  # noqa: ARG001
        raise HTTPException(status_code=403, detail="conversation denied")

    monkeypatch.setattr(attachment_access, "require_conversation_access", _deny)

    with pytest.raises(HTTPException) as exc_info:
        await attachment_access.require_attachment_access_via_artifact(
            file_id=FILE_AUDIO_ID,
            artifact_id="art_1",
            current_user=_user(),
        )

    assert exc_info.value.status_code == 403


async def test_conversation_access_denied_404_remapped_to_403(
    mock_artifact_service: dict,
    mock_get_metadata: dict,  # noqa: ARG001
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_artifact_service["artifact"] = _artifact()

    async def _deny(conversation_id: str, user_id: str) -> None:  # noqa: ARG001
        raise HTTPException(status_code=404, detail="conversation not found")

    monkeypatch.setattr(attachment_access, "require_conversation_access", _deny)

    with pytest.raises(HTTPException) as exc_info:
        await attachment_access.require_attachment_access_via_artifact(
            file_id=FILE_AUDIO_ID,
            artifact_id="art_1",
            current_user=_user(),
        )

    assert exc_info.value.status_code == 403


async def test_attachment_row_missing_returns_404(
    mock_artifact_service: dict,
    mock_get_metadata: dict,
    mock_require_conversation_access: list,  # noqa: ARG001
) -> None:
    mock_artifact_service["artifact"] = _artifact()
    mock_get_metadata["metadata"] = None

    with pytest.raises(HTTPException) as exc_info:
        await attachment_access.require_attachment_access_via_artifact(
            file_id=FILE_AUDIO_ID,
            artifact_id="art_1",
            current_user=_user(),
        )

    assert exc_info.value.status_code == 404


async def test_orphaned_attachment_uses_stored_metadata_conversation_id(
    mock_artifact_service: dict,
    mock_get_metadata: dict,
    mock_require_conversation_access: list,
) -> None:
    mock_artifact_service["artifact"] = _artifact(content={"audio_file_id": FILE_AUDIO_ID})
    mock_get_metadata["metadata"] = {
        "file_id": FILE_AUDIO_ID,
        "original_name": "ep1.mp3",
        "conversation_id": None,
        "metadata": {"conversation_id": "conv_1"},
        "s3_key": "k",
    }

    metadata = await attachment_access.require_attachment_access_via_artifact(
        file_id=FILE_AUDIO_ID,
        artifact_id="art_1",
        current_user=_user(),
    )

    assert metadata == mock_get_metadata["metadata"]
    assert mock_require_conversation_access == [("conv_1", canonical_test_user_id("auth0|owner"))]


async def test_attachment_from_different_conversation_returns_403(
    mock_artifact_service: dict,
    mock_get_metadata: dict,
    mock_require_conversation_access: list,
) -> None:
    mock_artifact_service["artifact"] = _artifact(content={"audio_file_id": FILE_AUDIO_ID})
    mock_get_metadata["metadata"] = {
        "file_id": FILE_AUDIO_ID,
        "original_name": "ep1.mp3",
        "conversation_id": "conv_other",
        "metadata": {"conversation_id": "conv_other"},
        "s3_key": "k",
    }

    with pytest.raises(HTTPException) as exc_info:
        await attachment_access.require_attachment_access_via_artifact(
            file_id=FILE_AUDIO_ID,
            artifact_id="art_1",
            current_user=_user(),
        )

    assert exc_info.value.status_code == 403
    assert mock_require_conversation_access == []


async def test_padded_attachment_conversation_metadata_does_not_match_artifact(
    mock_artifact_service: dict,
    mock_get_metadata: dict,
    mock_require_conversation_access: list,
) -> None:
    mock_artifact_service["artifact"] = _artifact(content={"audio_file_id": FILE_AUDIO_ID})
    mock_get_metadata["metadata"] = {
        "file_id": FILE_AUDIO_ID,
        "original_name": "ep1.mp3",
        "conversation_id": " conv_1 ",
        "s3_key": "k",
    }

    with pytest.raises(HTTPException) as exc_info:
        await attachment_access.require_attachment_access_via_artifact(
            file_id=FILE_AUDIO_ID,
            artifact_id="art_1",
            current_user=_user(),
        )

    assert exc_info.value.status_code == 403
    assert mock_require_conversation_access == []


async def test_attachment_row_conversation_overrides_stale_nested_metadata(
    mock_artifact_service: dict,
    mock_get_metadata: dict,
    mock_require_conversation_access: list,
) -> None:
    mock_artifact_service["artifact"] = _artifact(content={"audio_file_id": FILE_AUDIO_ID})
    mock_get_metadata["metadata"] = {
        "file_id": FILE_AUDIO_ID,
        "original_name": "ep1.mp3",
        "conversation_id": "conv_other",
        "metadata": {"conversation_id": "conv_1"},
        "s3_key": "k",
    }

    with pytest.raises(HTTPException) as exc_info:
        await attachment_access.require_attachment_access_via_artifact(
            file_id=FILE_AUDIO_ID,
            artifact_id="art_1",
            current_user=_user(),
        )

    assert exc_info.value.status_code == 403
    assert mock_require_conversation_access == []


async def test_file_id_inside_attachments_array_authorizes(
    mock_artifact_service: dict,
    mock_get_metadata: dict,
    mock_require_conversation_access: list,  # noqa: ARG001
) -> None:
    mock_artifact_service["artifact"] = _artifact(
        content={"attachments": [{"file_id": FILE_ATTACHMENT_ONE_ID}, {"file_id": FILE_ATTACHMENT_TWO_ID}]},
    )
    mock_get_metadata["metadata"] = {
        "file_id": FILE_ATTACHMENT_TWO_ID,
        "original_name": "x.pdf",
        "conversation_id": "conv_1",
        "s3_key": "k",
    }

    metadata = await attachment_access.require_attachment_access_via_artifact(
        file_id=FILE_ATTACHMENT_TWO_ID,
        artifact_id="art_1",
        current_user=_user(),
    )

    assert metadata["file_id"] == FILE_ATTACHMENT_TWO_ID
