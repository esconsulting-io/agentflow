"""Real catalog convergence over a disposable tenant database."""

from __future__ import annotations

import os

import pytest
from sqlalchemy import text

from framework.guardrails.definition import guardrail_id_for
from tests.fixtures.disposable_guardrail_tenant import disposable_guardrail_tenant

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.regression,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]

_ALLOWED = ["openai/gpt-5.4-mini", "openrouter/openai/gpt-oss-safeguard-20b"]


async def _upsert(db: object, *, slug: str, policy: str, model: str, cadence: str = "every_turn") -> None:
    await db.upsert_db_guardrail(
        id=guardrail_id_for(slug),
        slug=slug,
        label=slug,
        description="test guardrail",
        stage="prompt",
        execution_mode="background",
        evaluator_type="llm",
        default_policy=policy,
        default_model=model,
        allowed_models=_ALLOWED,
        default_config={},
        default_replacement_message="block",
        cadence=cadence,
    )


@pytest.mark.asyncio
async def test_catalog_refresh_updates_defaults_without_overwriting_tenant_state() -> None:
    async with disposable_guardrail_tenant("catalog") as (_tenant, db):
        await _upsert(db, slug="test_plain", policy="old policy", model=_ALLOWED[0])
        await _upsert(db, slug="test_custom", policy="old policy", model=_ALLOWED[0], cadence="first_message")
        async with db.async_session_factory() as session:
            await session.execute(
                text(
                    """
                    UPDATE guardrails
                    SET policy = 'tenant policy',
                        model = :model,
                        is_custom = true,
                        available_in_catalog = false,
                        updated_by_user_id = 'auth0|tenant-admin'
                    WHERE slug = 'test_custom'
                    """
                ),
                {"model": _ALLOWED[1]},
            )
            await session.commit()

        await _upsert(db, slug="test_plain", policy="new policy", model=_ALLOWED[1])
        await _upsert(db, slug="test_custom", policy="new policy", model=_ALLOWED[1], cadence="every_turn")

        plain = await db.get_db_guardrail(slug="test_plain")
        custom = await db.get_db_guardrail(slug="test_custom")
        assert {
            "policy": plain["policy"],
            "model": plain["model"],
            "default_policy": plain["default_policy"],
            "cadence": plain["cadence"],
            "is_custom": plain["is_custom"],
        } == {
            "policy": "new policy",
            "model": _ALLOWED[1],
            "default_policy": "new policy",
            "cadence": "every_turn",
            "is_custom": False,
        }
        assert {
            "policy": custom["policy"],
            "model": custom["model"],
            "default_policy": custom["default_policy"],
            "cadence": custom["cadence"],
            "default_cadence": custom["default_cadence"],
            "available_in_catalog": custom["available_in_catalog"],
            "updated_by_user_id": custom["updated_by_user_id"],
            "is_custom": custom["is_custom"],
        } == {
            "policy": "tenant policy",
            "model": _ALLOWED[1],
            "default_policy": "new policy",
            "cadence": "first_message",
            "default_cadence": "every_turn",
            "available_in_catalog": False,
            "updated_by_user_id": "auth0|tenant-admin",
            "is_custom": True,
        }
        active_slugs = {row["slug"] for row in await db.list_active_db_guardrails()}
        assert "test_custom" in active_slugs
