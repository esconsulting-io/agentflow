"""Guardrail catalog defaults and tenant settings."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import json
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import text
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.guardrails.definition import GuardrailDefinition
from agentflow_core.utils.db_session import session_scope, write_scope

if TYPE_CHECKING:
    from agentflow_core.database.postgresql import PostgreSQLSessionPool


# Upsert the code-declared guardrails and move untouched agent instances to the new defaults; see upsert_db_guardrails.
_UPSERT_GUARDRAILS_SQL = """
                        WITH previous AS (
                            SELECT id, default_policy, default_model, default_config, default_replacement_message,
                                   default_cadence, default_check_every_n_messages, default_on_violation
                            FROM guardrails
                            WHERE id IN (
                                SELECT CAST(entry->>'id' AS uuid)
                                FROM jsonb_array_elements(CAST(:rows AS jsonb)) AS entry
                            )
                        ),
                        upserted AS (
                        INSERT INTO guardrails (
                            id, slug, label, description, stage, execution_mode, evaluator_type,
                            policy, model, config, replacement_message, cadence, check_every_n_messages, on_violation,
                            available, customized,
                            default_policy, default_model, default_config, default_replacement_message,
                            default_cadence, default_check_every_n_messages, default_on_violation
                        )
                        SELECT
                            s.id, s.slug, s.label, s.description, s.stage, s.execution_mode, s.evaluator_type,
                            s.default_policy, s.default_model, s.default_config, s.default_replacement_message,
                            s.default_cadence, s.default_check_every_n_messages, s.default_on_violation,
                            true, false,
                            s.default_policy, s.default_model, s.default_config, s.default_replacement_message,
                            s.default_cadence, s.default_check_every_n_messages, s.default_on_violation
                        FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS s(
                            id uuid, slug text, label text, description text, stage text, execution_mode text,
                            evaluator_type text, default_policy text, default_model text, default_config jsonb,
                            default_replacement_message text, default_cadence text,
                            default_check_every_n_messages integer, default_on_violation text
                        )
                        ON CONFLICT (id) DO UPDATE SET
                            slug = EXCLUDED.slug,
                            label = EXCLUDED.label,
                            description = EXCLUDED.description,
                            stage = EXCLUDED.stage,
                            execution_mode = EXCLUDED.execution_mode,
                            evaluator_type = EXCLUDED.evaluator_type,
                            default_policy = EXCLUDED.default_policy,
                            default_model = EXCLUDED.default_model,
                            default_config = EXCLUDED.default_config,
                            default_replacement_message = EXCLUDED.default_replacement_message,
                            default_cadence = EXCLUDED.default_cadence,
                            default_check_every_n_messages = EXCLUDED.default_check_every_n_messages,
                            default_on_violation = EXCLUDED.default_on_violation,
                            policy = CASE WHEN guardrails.customized
                                THEN guardrails.policy ELSE EXCLUDED.default_policy END,
                            model = CASE WHEN guardrails.customized
                                THEN guardrails.model ELSE EXCLUDED.default_model END,
                            config = CASE WHEN guardrails.customized
                                THEN guardrails.config ELSE EXCLUDED.default_config END,
                            replacement_message = CASE WHEN guardrails.customized
                                THEN guardrails.replacement_message ELSE EXCLUDED.default_replacement_message END,
                            cadence = CASE WHEN guardrails.customized
                                THEN guardrails.cadence ELSE EXCLUDED.default_cadence END,
                            check_every_n_messages = CASE WHEN guardrails.customized
                                THEN guardrails.check_every_n_messages ELSE EXCLUDED.default_check_every_n_messages END,
                            on_violation = CASE WHEN guardrails.customized
                                THEN guardrails.on_violation ELSE EXCLUDED.default_on_violation END,
                            archived_at = NULL,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE (guardrails.slug, guardrails.label, guardrails.description,
                               guardrails.stage, guardrails.execution_mode, guardrails.evaluator_type,
                               guardrails.default_policy, guardrails.default_model,
                               guardrails.default_config, guardrails.default_replacement_message,
                               guardrails.default_cadence, guardrails.default_check_every_n_messages,
                               guardrails.default_on_violation, guardrails.archived_at IS NULL)
                            IS DISTINCT FROM
                              (EXCLUDED.slug, EXCLUDED.label, EXCLUDED.description,
                               EXCLUDED.stage, EXCLUDED.execution_mode, EXCLUDED.evaluator_type,
                               EXCLUDED.default_policy, EXCLUDED.default_model,
                               EXCLUDED.default_config, EXCLUDED.default_replacement_message,
                               EXCLUDED.default_cadence, EXCLUDED.default_check_every_n_messages,
                               EXCLUDED.default_on_violation, true)
                           OR (NOT guardrails.customized AND
                               (guardrails.policy, guardrails.model, guardrails.config,
                                guardrails.replacement_message, guardrails.cadence,
                                guardrails.check_every_n_messages, guardrails.on_violation)
                               IS DISTINCT FROM
                               (EXCLUDED.default_policy, EXCLUDED.default_model, EXCLUDED.default_config,
                                EXCLUDED.default_replacement_message, EXCLUDED.default_cadence,
                                EXCLUDED.default_check_every_n_messages, EXCLUDED.default_on_violation))
                        RETURNING id, default_policy, default_model, default_config, default_replacement_message,
                                  default_cadence, default_check_every_n_messages, default_on_violation
                        )
                        UPDATE agent_guardrails AS instance
                        SET policy = upserted.default_policy,
                            model = upserted.default_model,
                            config = upserted.default_config,
                            replacement_message = upserted.default_replacement_message,
                            cadence = upserted.default_cadence,
                            check_every_n_messages = upserted.default_check_every_n_messages,
                            on_violation = upserted.default_on_violation,
                            updated_at = CURRENT_TIMESTAMP
                        FROM previous JOIN upserted ON upserted.id = previous.id
                        WHERE instance.guardrail_id = previous.id
                          AND instance.archived_at IS NULL
                          AND (instance.policy, instance.model, instance.config, instance.replacement_message,
                               instance.cadence, instance.check_every_n_messages, instance.on_violation)
                              IS NOT DISTINCT FROM
                              (previous.default_policy, previous.default_model, previous.default_config,
                               previous.default_replacement_message, previous.default_cadence,
                               previous.default_check_every_n_messages, previous.default_on_violation)
                          AND (previous.default_policy, previous.default_model, previous.default_config,
                               previous.default_replacement_message, previous.default_cadence,
                               previous.default_check_every_n_messages, previous.default_on_violation)
                              IS DISTINCT FROM
                              (upserted.default_policy, upserted.default_model, upserted.default_config,
                               upserted.default_replacement_message, upserted.default_cadence,
                               upserted.default_check_every_n_messages, upserted.default_on_violation)
                        """


def _guardrail_catalog_row(definition: GuardrailDefinition, default_model: str | None) -> dict[str, Any]:
    """One ``jsonb_to_recordset`` entry for the guardrail catalog upsert."""
    return {
        "id": definition.id,
        "slug": definition.slug,
        "label": definition.label,
        "description": definition.description,
        "stage": definition.stage,
        "execution_mode": definition.execution_mode,
        "evaluator_type": definition.evaluator_type,
        "default_policy": definition.default_policy,
        "default_model": default_model,
        "default_config": definition.default_config,
        "default_replacement_message": definition.default_replacement_message,
        "default_cadence": definition.cadence,
        "default_check_every_n_messages": definition.default_check_every_n_messages,
        "default_on_violation": definition.default_on_violation,
    }


@dataclass(frozen=True, slots=True)
class GuardrailCatalogStore:
    db: PostgreSQLSessionPool

    _GUARDRAIL_COLUMNS = (
        "id::text AS id, slug, label, description, stage, execution_mode, evaluator_type, policy, model, config, "
        "replacement_message, cadence, check_every_n_messages, on_violation, available, customized, "
        "default_policy, default_model, default_config, default_replacement_message, default_cadence, "
        "default_check_every_n_messages, default_on_violation, "
        "created_by_user_id, updated_by_user_id, created_at, updated_at"
    )

    async def upsert_db_guardrails(
        self,
        definitions: Sequence[tuple[GuardrailDefinition, str | None]],
        *,
        session: AsyncSession | None = None,
    ) -> None:
        """Converge the code-declared guardrails into the catalog in one statement.

        Each entry is a definition with the default model resolved for this tenant. New rows start with effective
        values equal to the shipped defaults. On conflict the code-owned metadata and defaults are refreshed, and the
        effective values follow the new defaults until the tenant customizes the guardrail. ``available`` is
        tenant-owned and never changes here.

        An agent instance whose settings equal the previous shipped defaults (not customized) moves to the new
        defaults in the same statement, so a re-resolved default model or a changed built-in default reaches every
        agent holding the untouched guardrail. Customized instances, and tenant edits to the catalog row, never
        rewrite an instance.
        """
        if not definitions:
            return
        rows = [_guardrail_catalog_row(definition, default_model) for definition, default_model in definitions]
        try:
            async with write_scope(self.db, session) as session:
                await session.execute(
                    text(_UPSERT_GUARDRAILS_SQL),
                    {"rows": json.dumps(rows)},
                )
        except SQLAlchemyError as e:
            e.add_note("Failed to upsert guardrail catalog")
            raise

    async def get_db_guardrail(
        self, slug: str, *, session: AsyncSession | None = None, for_update: bool = False
    ) -> dict[str, Any] | None:
        """The active catalog row for ``slug``, or ``None``; ``for_update`` locks it in the caller's transaction."""
        lock = " FOR UPDATE" if for_update else ""
        try:
            async with session_scope(self.db, session) as scoped_session:
                result = await scoped_session.execute(
                    text(
                        f"SELECT {self._GUARDRAIL_COLUMNS} FROM guardrails "  # noqa: S608  # QRY-5[literal-fragment]: _GUARDRAIL_COLUMNS constant and a literal lock clause
                        f"WHERE slug = :slug AND archived_at IS NULL{lock}"
                    ),
                    {"slug": slug},
                )
                row = result.fetchone()
                return dict(row._mapping) if row else None
        except SQLAlchemyError as e:
            e.add_note(f"Failed to get guardrail {slug!r}")
            raise

    async def list_active_db_guardrails(self, *, session: AsyncSession | None = None) -> list[dict[str, Any]]:
        """Active guardrail rows, available or not (archived rows excluded), for tenant settings reads."""
        try:
            async with session_scope(self.db, session) as scoped_session:
                result = await scoped_session.execute(
                    text(f"SELECT {self._GUARDRAIL_COLUMNS} FROM guardrails WHERE archived_at IS NULL ORDER BY slug")  # noqa: S608  # QRY-5[module-constant]: _GUARDRAIL_COLUMNS class constant
                )
                return [dict(row._mapping) for row in result.fetchall()]
        except SQLAlchemyError as e:
            e.add_note("Failed to list active guardrails")
            raise

    async def insert_db_guardrail_in_session(
        self,
        session: AsyncSession,
        *,
        slug: str,
        label: str,
        description: str,
        stage: str,
        execution_mode: str,
        policy: str,
        model: str,
        replacement_message: str,
        cadence: str,
        check_every_n_messages: int,
        on_violation: str,
        created_by: str,
    ) -> dict[str, Any]:
        """Insert a tenant-authored LLM guardrail whose shipped defaults are its initial settings."""
        result = await session.execute(
            text(
                f"""
                INSERT INTO guardrails (
                    id, slug, label, description, stage, execution_mode, evaluator_type, policy, model,
                    replacement_message, cadence, check_every_n_messages, on_violation,
                    default_policy, default_model, default_replacement_message, default_cadence,
                    default_check_every_n_messages, default_on_violation,
                    created_by_user_id, updated_by_user_id
                ) VALUES (
                    gen_random_uuid(), :slug, :label, :description, :stage, :execution_mode, 'llm', :policy, :model,
                    :replacement_message, :cadence, :check_every_n_messages, :on_violation,
                    :policy, :model, :replacement_message, :cadence, :check_every_n_messages, :on_violation,
                    :created_by, :created_by
                )
                RETURNING {self._GUARDRAIL_COLUMNS}
                """  # noqa: S608  # QRY-5[module-constant]: _GUARDRAIL_COLUMNS class constant
            ),
            {
                "slug": slug,
                "label": label,
                "description": description,
                "stage": stage,
                "execution_mode": execution_mode,
                "policy": policy,
                "model": model,
                "replacement_message": replacement_message,
                "cadence": cadence,
                "check_every_n_messages": check_every_n_messages,
                "on_violation": on_violation,
                "created_by": created_by,
            },
        )
        return dict(result.mappings().one())

    async def update_db_guardrail_settings_in_session(
        self,
        session: AsyncSession,
        slug: str,
        *,
        policy: str | None,
        model: str | None,
        replacement_message: str,
        config: dict[str, object],
        cadence: str,
        check_every_n_messages: int,
        on_violation: str,
        available: bool,
        updated_by: str,
    ) -> dict[str, Any] | None:
        """Write the tenant settings of one active catalog row; ``None`` when no such row exists.

        ``customized`` is computed in the statement against the row's own ``default_*`` columns, so a submission equal
        to them returns the guardrail to its default state whatever the in-process definitions say.
        """
        result = await session.execute(
            text(
                f"""
                UPDATE guardrails
                SET
                    policy = CAST(:policy AS text),
                    model = CAST(:model AS text),
                    replacement_message = CAST(:replacement_message AS text),
                    config = CAST(:config AS jsonb),
                    cadence = CAST(:cadence AS text),
                    check_every_n_messages = :check_every_n_messages,
                    on_violation = CAST(:on_violation AS text),
                    available = :available,
                    customized = (
                        CAST(:policy AS text) IS DISTINCT FROM default_policy
                        OR CAST(:model AS text) IS DISTINCT FROM default_model
                        OR CAST(:replacement_message AS text) IS DISTINCT FROM default_replacement_message
                        OR CAST(:config AS jsonb) IS DISTINCT FROM default_config
                        OR CAST(:cadence AS text) IS DISTINCT FROM default_cadence
                        OR :check_every_n_messages <> default_check_every_n_messages
                        OR CAST(:on_violation AS text) <> default_on_violation
                    ),
                    updated_by_user_id = :updated_by,
                    updated_at = CURRENT_TIMESTAMP
                WHERE slug = :slug AND archived_at IS NULL
                RETURNING {self._GUARDRAIL_COLUMNS}
                """  # noqa: S608  # QRY-5[module-constant]: _GUARDRAIL_COLUMNS class constant
            ),
            {
                "policy": policy,
                "model": model,
                "replacement_message": replacement_message,
                "config": json.dumps(config),
                "cadence": cadence,
                "check_every_n_messages": check_every_n_messages,
                "on_violation": on_violation,
                "available": available,
                "updated_by": updated_by,
                "slug": slug,
            },
        )
        row = result.fetchone()
        return dict(row._mapping) if row else None

    async def archive_db_guardrail_in_session(self, session: AsyncSession, slug: str, *, archived_by: str) -> int:
        """Archive one active catalog row and archive every live agent instance of it; return the instances archived.

        Saved run metadata keeps the slug, so past reviews still render the guardrail by id.
        """
        result = await session.execute(
            text(
                """
                WITH archived AS (
                    UPDATE guardrails
                    SET archived_at = CURRENT_TIMESTAMP, updated_by_user_id = :archived_by,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE slug = :slug AND archived_at IS NULL
                    RETURNING id
                )
                UPDATE agent_guardrails AS instance
                SET archived_at = CURRENT_TIMESTAMP, updated_by_user_id = :archived_by, updated_at = CURRENT_TIMESTAMP
                FROM archived
                WHERE instance.guardrail_id = archived.id AND instance.archived_at IS NULL
                """
            ),
            {"slug": slug, "archived_by": archived_by},
        )
        return cast(CursorResult[Any], result).rowcount  # stubs type DML execute() as Result
