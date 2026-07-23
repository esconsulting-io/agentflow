"""Real-DB checks for the tenant guardrail settings write paths.

These exercise ``set_guardrail_setting`` and ``set_guardrail_available_in_catalog``
against real Postgres (asyncpg). Unit fakes cannot catch two failure modes here:
the ``UPDATE ... RETURNING`` clause must project every column the payload reads
(else KeyError), and the reused named params in the ``is_custom`` expression must
carry unambiguous types (else asyncpg ``AmbiguousParameterError``).
"""

from __future__ import annotations

import os

import pytest
from sqlalchemy import text

from framework.services import tenant_config_service
from framework.services.tenant_config_service import (
    get_guardrail_settings,
    set_guardrail_available_in_catalog,
    set_guardrail_setting,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
        reason="DATABASE_URL or TENANT required",
    ),
]

TENANT = os.getenv("TENANT", "syncly")


@pytest.fixture(autouse=True)
def _bind_tenant_and_stub_probe(monkeypatch):
    from framework.database.connection import set_current_tenant

    set_current_tenant(TENANT)

    # The model-credential probe runs before the UPDATE and needs live API keys
    # that CI does not carry; stub it so the DB write path is what is exercised.
    async def _noop_probe(**_kwargs):
        return None

    monkeypatch.setattr(tenant_config_service, "probe_guardrail_model", _noop_probe)
    yield


@pytest.mark.asyncio
async def test_set_guardrail_setting_returns_full_payload_over_real_postgres() -> None:
    current = {item["id"]: item for item in await get_guardrail_settings()}["pii_detection"]

    result = await set_guardrail_setting(
        "pii_detection",
        policy="Flag secrets and confidential identifiers.",
        replacement_message="Blocked for sensitive content.",
        model=current["model"],
        config=current["config"],
        cadence=current["cadence"],
        enabled=True,
        updated_by="guardrail-settings-integration-test",
    )

    # Payload must carry every advertised field — cadence and available_in_catalog
    # are only present when the RETURNING clause projects them. A policy update
    # leaves available_in_catalog untouched, so it must round-trip the prior value.
    assert result["cadence"] == current["cadence"]
    assert result["available_in_catalog"] == current["available_in_catalog"]
    assert isinstance(result["available_in_catalog"], bool)
    assert result["policy"] == "Flag secrets and confidential identifiers."
    assert result["is_custom"] is True


@pytest.mark.asyncio
async def test_set_guardrail_available_in_catalog_round_trips_over_real_postgres() -> None:
    from framework.database.connection import get_database

    actor = "guardrail-availability-actor"
    try:
        toggled = await set_guardrail_available_in_catalog("pii_detection", available=False, updated_by=actor)
        assert toggled["available_in_catalog"] is False

        reread = {item["id"]: item for item in await get_guardrail_settings()}["pii_detection"]
        assert reread["available_in_catalog"] is False

        # The visibility flip must record durable actor attribution — these are
        # compliance controls, so the editor is persisted like set_guardrail_setting.
        db = await get_database()
        async with db.async_session_factory() as session:
            updated_by = (
                await session.execute(text("SELECT updated_by_user_id FROM guardrails WHERE slug = 'pii_detection'"))
            ).scalar()
        assert updated_by == actor
    finally:
        await set_guardrail_available_in_catalog(
            "pii_detection", available=True, updated_by="guardrail-settings-integration-test"
        )
