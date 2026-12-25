"""Explicit activation in test-owned tenant databases, never ambient state."""

from datetime import datetime, timezone
import hashlib
import json

import pytest
from sqlalchemy import text

from agentflow_core.catalog_authoring.catalog_ownership_activation import change_catalog_ownership_activation
from agentflow_core.database.connection import get_database


def drain_receipt(tenant):
    return {
        "contract_version": 1,
        "tenant": tenant,
        "observed_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "inventory_complete": True,
        "required_roles": ["owned-test-process"],
        "roles": [
            {
                "role": "owned-test-process",
                "source_sha": "0" * 40,
                "image_digest": "sha256:" + "0" * 64,
                "reader_capability": "catalog_owner_v1",
                "running_tasks": ["owned-local-pytest"],
                "pending_tasks": [],
                "old_tasks": [],
                "stopped_and_disabled": False,
            }
        ],
        "old_inflight_requests": 0,
        "old_queued_saves": 0,
        "old_queued_receipt_mutations": 0,
        "old_launch_paths_disabled": True,
        "scoped_creation_ingress_frozen": True,
        "legacy_receipt_mutations_frozen": True,
        "external_approval_reference": "owned-disposable-test-only",
    }


@pytest.fixture
async def active_catalog_owner_writes(processing_tenant):
    db = await get_database()
    raw = json.dumps(drain_receipt(processing_tenant)).encode()
    digest = hashlib.sha256(raw).hexdigest()
    async with db.async_session_factory() as session, session.begin():
        revision = (
            await session.execute(text("SELECT revision FROM catalog_ownership_activation WHERE id=1"))
        ).scalar_one()
        await change_catalog_ownership_activation(
            session,
            tenant=processing_tenant,
            expected_revision=revision,
            receipt_raw=raw,
            receipt_sha256=digest,
            apply=True,
        )
    yield
    async with db.async_session_factory() as session, session.begin():
        revision = (
            await session.execute(text("SELECT revision FROM catalog_ownership_activation WHERE id=1"))
        ).scalar_one()
        await change_catalog_ownership_activation(
            session, tenant=processing_tenant, expected_revision=revision, deactivate=True, apply=True
        )
