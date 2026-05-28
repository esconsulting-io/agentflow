from __future__ import annotations

import pytest

from framework.database.migration_models import Attachment
from framework.database.postgresql import _attachment_link_conflicts

pytestmark = pytest.mark.unit


def _attachment(*, conversation_id: str | None = None, part_id: str | None = None) -> Attachment:
    return Attachment(
        id="file_1",
        conversation_id=conversation_id,
        part_id=part_id,
        filename="doc.txt",
        file_type="txt",
        file_size=12,
        file_path="/tmp/doc.txt",
    )


def test_attachment_link_conflict_rejects_different_conversation() -> None:
    attachment = _attachment(conversation_id="conv_other")

    assert _attachment_link_conflicts(attachment, part_id="part_1", conversation_id="conv_1")


def test_attachment_link_conflict_rejects_different_part_in_same_conversation() -> None:
    attachment = _attachment(conversation_id="conv_1", part_id="part_old")

    assert _attachment_link_conflicts(attachment, part_id="part_new", conversation_id="conv_1")


def test_attachment_link_conflict_allows_unclaimed_attachment() -> None:
    attachment = _attachment()

    assert not _attachment_link_conflicts(attachment, part_id="part_1", conversation_id="conv_1")


def test_attachment_link_conflict_allows_idempotent_same_target() -> None:
    attachment = _attachment(conversation_id="conv_1", part_id="part_1")

    assert not _attachment_link_conflicts(attachment, part_id="part_1", conversation_id="conv_1")
