"""Real-DB convergence test for ``upsert_db_guardrail`` default refresh.

Exercises the ``ON CONFLICT`` behavior against a live Postgres: a re-sync with a
changed shipped default must refresh a non-custom row's effective columns while
preserving a customized row. Skipped unless ``DATABASE_URL`` is set (mirrors the
repo's other real-DB tests).

Isolation is row-scoped: the test only touches its own synthetic slugs and
cleans them up before and after. It never drops/recreates the shared
``guardrails`` table (the ``agent_guardrails`` FK depends on it) and never
``CASCADE``-deletes, so other tests' catalog + junction rows are untouched.
"""

from __future__ import annotations

import os

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url

from framework.guardrails.definition import guardrail_id_for
from tests.utils.postgresql_helpers import make_postgresql_db

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="requires a live DATABASE_URL"),
]

_ALLOWED = ["openai/gpt-5.4-mini", "openrouter/openai/gpt-oss-safeguard-20b"]
_SLUGS = ("gr_resync_plain", "gr_resync_custom")
_HIDDEN_SLUG = "gr_hidden_updater"


def _async_dsn() -> str:
    # ``render_as_string(hide_password=False)`` — ``str(URL)`` masks the password as ``***``.
    return (
        make_url(os.environ["DATABASE_URL"]).set(drivername="postgresql+asyncpg").render_as_string(hide_password=False)
    )


async def _cleanup(db, slugs: tuple[str, ...]) -> None:
    """Row-scoped teardown: drop only this test's synthetic guardrails (FK-safe)."""
    async with db.async_session_factory() as session:
        await session.execute(
            text(
                "DELETE FROM agent_guardrails WHERE guardrail_id IN "
                "(SELECT id FROM guardrails WHERE slug = ANY(:slugs))"
            ),
            {"slugs": list(slugs)},
        )
        await session.execute(text("DELETE FROM guardrails WHERE slug = ANY(:slugs)"), {"slugs": list(slugs)})
        await session.commit()


async def _upsert(db, *, slug: str, policy: str, model: str, cadence: str = "every_turn") -> None:
    await db.upsert_db_guardrail(
        id=guardrail_id_for(slug),
        slug=slug,
        label=slug,
        description="d",
        stage="prompt",
        execution_mode="background",
        evaluator_type="llm",
        default_policy=policy,
        default_model=model,
        allowed_models=_ALLOWED,
        default_config={},
        default_replacement_message="block",
        cadence=cadence,
        default_enabled=True,
    )


@pytest.mark.asyncio
async def test_resync_refreshes_non_custom_row_and_preserves_custom() -> None:
    db = make_postgresql_db(_async_dsn())
    await db.initialize()
    try:
        await _cleanup(db, _SLUGS)

        # First sync seeds effective == default for both.
        await _upsert(db, slug="gr_resync_plain", policy="old policy", model="openai/gpt-5.4-mini")
        await _upsert(
            db,
            slug="gr_resync_custom",
            policy="old policy",
            model="openai/gpt-5.4-mini",
            cadence="first_message",
        )

        # Operator customizes gr_resync_custom (what set_guardrail_setting does).
        async with db.async_session_factory() as session:
            await session.execute(
                text(
                    "UPDATE guardrails SET policy = 'MY POLICY', model = :m, is_custom = true "
                    "WHERE slug = 'gr_resync_custom'"
                ),
                {"m": "openrouter/openai/gpt-oss-safeguard-20b"},
            )
            await session.commit()

        # Ship a new default and re-sync both.
        await _upsert(db, slug="gr_resync_plain", policy="new policy", model="openrouter/openai/gpt-oss-safeguard-20b")
        await _upsert(
            db,
            slug="gr_resync_custom",
            policy="new policy",
            model="openrouter/openai/gpt-oss-safeguard-20b",
            cadence="every_turn",
        )

        plain = await db.get_db_guardrail(slug="gr_resync_plain")
        custom = await db.get_db_guardrail(slug="gr_resync_custom")

        # Non-custom row tracks the new shipped default.
        assert plain["is_custom"] is False
        assert plain["policy"] == "new policy"
        assert plain["model"] == "openrouter/openai/gpt-oss-safeguard-20b"
        assert plain["default_policy"] == "new policy"
        assert plain["cadence"] == "every_turn"
        assert plain["default_cadence"] == "every_turn"

        # Customized row keeps its effective values while defaults advance.
        assert custom["is_custom"] is True
        assert custom["policy"] == "MY POLICY"
        assert custom["model"] == "openrouter/openai/gpt-oss-safeguard-20b"
        assert custom["default_policy"] == "new policy"
        assert custom["cadence"] == "first_message"
        assert custom["default_cadence"] == "every_turn"
    finally:
        await _cleanup(db, _SLUGS)
        await db.close()


@pytest.mark.asyncio
async def test_active_listing_ignores_catalog_visibility_and_persists_updater() -> None:
    db = make_postgresql_db(_async_dsn())
    await db.initialize()
    try:
        await _cleanup(db, (_HIDDEN_SLUG,))
        await _upsert(db, slug=_HIDDEN_SLUG, policy="p", model="openai/gpt-5.4-mini")

        # Hide from catalog + disable + record an updater (what set_guardrail_setting does).
        async with db.async_session_factory() as session:
            await session.execute(
                text(
                    "UPDATE guardrails SET available_in_catalog = false, enabled = false, "
                    "updated_by_user_id = 'user-x' WHERE slug = :slug"
                ),
                {"slug": _HIDDEN_SLUG},
            )
            await session.commit()

        # Fix C: the catalog-agnostic listing still returns the hidden row so
        # enforcement/settings can honor it, regardless of catalog visibility.
        active_slugs = {r["slug"] for r in await db.list_active_db_guardrails()}
        assert _HIDDEN_SLUG in active_slugs

        # Fix D: the updater identity round-trips through the selected columns.
        row = await db.get_db_guardrail(slug=_HIDDEN_SLUG)
        assert row["updated_by_user_id"] == "user-x"
        assert row["enabled"] is False
    finally:
        await _cleanup(db, (_HIDDEN_SLUG,))
        await db.close()
