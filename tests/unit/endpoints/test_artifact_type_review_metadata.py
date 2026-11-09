from __future__ import annotations

import pytest

from app.api_errors import ApiError
from app.endpoints import artifact_types

pytestmark = [pytest.mark.unit]


def test_review_metadata_accepts_declared_resolver_action() -> None:
    artifact_types._validate_review_metadata(
        artifact_name="custom_draft",
        actions={"sent": "sent_at"},
        requires_review=True,
        review_resolves_on=["sent"],
    )


def test_review_metadata_accepts_declared_event_resolver_action(monkeypatch) -> None:
    monkeypatch.setattr(artifact_types, "get_event_actions", lambda _artifact_name: frozenset({"row_created"}))

    artifact_types._validate_review_metadata(
        artifact_name="custom_draft",
        actions={},
        requires_review=True,
        review_resolves_on=["row_created"],
    )


def test_review_metadata_requires_resolver_when_review_required() -> None:
    with pytest.raises(ApiError) as exc:
        artifact_types._validate_review_metadata(
            artifact_name="custom_draft",
            actions={"sent": "sent_at"},
            requires_review=True,
            review_resolves_on=[],
        )

    assert (exc.value.status_code, exc.value.body.code) == (422, "artifact_type_invalid")
    assert "requires at least one" in exc.value.body.message


def test_review_metadata_rejects_resolvers_when_review_is_disabled() -> None:
    with pytest.raises(ApiError) as exc:
        artifact_types._validate_review_metadata(
            artifact_name="custom_draft",
            actions={"sent": "sent_at"},
            requires_review=False,
            review_resolves_on=["sent"],
        )

    assert (exc.value.status_code, exc.value.body.code) == (422, "artifact_type_invalid")
    assert "cannot declare review_resolves_on" in exc.value.body.message


def test_review_metadata_rejects_unknown_resolver_action() -> None:
    with pytest.raises(ApiError) as exc:
        artifact_types._validate_review_metadata(
            artifact_name="custom_draft",
            actions={"sent": "sent_at"},
            requires_review=True,
            review_resolves_on=["scheduled"],
        )

    assert (exc.value.status_code, exc.value.body.code) == (422, "artifact_type_invalid")
    assert "must also be declared in actions" in exc.value.body.message


def test_review_metadata_rejects_malformed_resolver_action() -> None:
    with pytest.raises(ApiError) as exc:
        artifact_types._validate_review_metadata(
            artifact_name="custom_draft",
            actions={"Bad Name": "bad_at"},
            requires_review=True,
            review_resolves_on=["Bad Name"],
        )

    assert (exc.value.status_code, exc.value.body.code) == (422, "artifact_type_invalid")
    assert "must match" in exc.value.body.message
