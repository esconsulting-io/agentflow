"""Catalog ownership inputs and server-owned receipts reject unsupported values."""

import hashlib
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from framework.services.catalog_ownership import catalog_owners
from framework.services.catalog_ownership_activation import (
    CatalogOwnershipActivationInvalid,
    change_catalog_ownership_activation,
    parse_drain_receipt,
)
from framework.services.scoped_resource_binding_service import ScopedResourceBindingService
from tests.fixtures.catalog_ownership import drain_receipt

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]


@pytest.mark.parametrize("input_kind", ["parsed-model", "mutable-buffer"])
async def test_activation_rejects_mutable_receipt_inputs_before_sql(input_kind):
    raw = json.dumps(drain_receipt("owned-test")).encode()
    digest = hashlib.sha256(raw).hexdigest()
    receipt = parse_drain_receipt(raw, digest) if input_kind == "parsed-model" else bytearray(raw)
    session = MagicMock()
    session.execute = AsyncMock(side_effect=AssertionError("Mutable receipts must be rejected before SQL"))
    with pytest.raises(CatalogOwnershipActivationInvalid, match="immutable raw bytes"):
        await change_catalog_ownership_activation(
            session,
            tenant="owned-test",
            expected_revision=0,
            receipt_raw=receipt,
            receipt_sha256=digest,
            apply=True,
        )
    session.execute.assert_not_awaited()


@pytest.mark.parametrize("resource_ids", [[11111111111111111111111111111111], [None], ("id",)])
async def test_catalog_owner_lookup_rejects_non_string_id_lists_before_sql(resource_ids):
    session = MagicMock()
    session.execute = AsyncMock(side_effect=AssertionError("Unsupported IDs must be rejected before SQL"))
    with pytest.raises(ValueError, match=r"^Catalog resource IDs must be a list of strings\.$"):
        await catalog_owners(session, "skill", resource_ids)
    session.execute.assert_not_awaited()


@pytest.mark.parametrize("kind", ["skill", "artifact_type"])
@pytest.mark.parametrize("field", ["scoped_creation", "scoped_creation_scope_type", "scoped_creation_scope_id"])
async def test_public_binding_rejects_internal_receipt_before_database(kind, field):
    async def database():
        raise AssertionError("Reserved ownership fields must be rejected before database access")

    service = ScopedResourceBindingService(database_provider=database)
    with pytest.raises(ValueError, match="^Catalog creation ownership receipts are internal and immutable\\.$"):
        await service.upsert_binding(
            provider="external",
            scope_type="hq",
            scope_id="owned",
            resource_type=kind,
            resource_id="00000000-0000-0000-0000-000000000001",
            binding_document={field: True},
        )
