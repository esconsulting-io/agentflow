"""Content-free, per-provider-call parameters retained with the owning conversation."""

from collections.abc import Sequence
import hashlib
import json
from typing import Any, Literal, NamedTuple, TypedDict

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from framework.context.saved_agent_definition import SavedAgentDefinition
from framework.database.bounded_transaction import TimeoutProfile, apply_profile
from framework.database.connection import get_database, tenant_context
from framework.llm.response_formats import validate_response_format
from framework.logging.enhanced_logger import get_logger
from framework.utils.db_session import session_scope, write_scope
from framework.utils.json_types import JsonObject


class LLMRequestParameters(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    model_id: str = Field(min_length=1, max_length=255)
    temperature: float | None = Field(default=None, ge=0, le=2)
    max_tokens: int | None = Field(default=None, gt=0)
    top_p: float | None = Field(default=None, ge=0, le=1)
    frequency_penalty: float | None = Field(default=None, ge=-2, le=2)
    presence_penalty: float | None = Field(default=None, ge=-2, le=2)
    response_format_type: Literal["text", "json_object", "json_schema"] | None = None
    response_format_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class DispatchedGenerationParameters(TypedDict):
    """The effective wire settings of one provider call, under the common Lab and replay field names."""

    model: str
    max_tokens: int | None
    response_format: JsonObject | None
    temperature: float | None
    top_p: float | None
    frequency_penalty: float | None
    presence_penalty: float | None


class ParameterBackfillPage(TypedDict):
    """Outcome of one ``backfill_parameter_page`` pass."""

    scanned: int
    eligible: int
    skipped: int
    applied: bool
    next_after: str | None
    complete: bool


def response_format_digest(value: object) -> str:
    validated = validate_response_format(value)
    return hashlib.sha256(json.dumps(validated, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def dispatched_generation_parameters(
    params: JsonObject, *, model: str, max_tokens: int | None, response_format: JsonObject | None
) -> DispatchedGenerationParameters:
    """Retain the effective wire settings under the common Lab and replay field names."""
    return {
        "model": model,
        "max_tokens": max_tokens,
        "response_format": response_format,
        "temperature": params.get("temperature"),
        "top_p": params.get("top_p"),
        "frequency_penalty": params.get("frequency_penalty"),
        "presence_penalty": params.get("presence_penalty"),
    }


def parameters_from_request(params: JsonObject) -> LLMRequestParameters:
    response_format = params.get("response_format")
    return LLMRequestParameters.model_validate(
        {
            "model_id": params["model"],
            **{
                key: params.get(key)
                for key in ("temperature", "max_tokens", "top_p", "frequency_penalty", "presence_penalty")
            },
            "response_format_type": response_format["type"] if response_format is not None else None,
            "response_format_sha256": response_format_digest(response_format) if response_format is not None else None,
        }
    )


async def record_parameters(
    *, tenant_id: str, context: Any, usage_event_key: str, params: JsonObject, session: AsyncSession | None = None
) -> None:
    conversation_id = getattr(context, "conversation_id", None)
    call_id = getattr(context, "call_id", None)
    if not conversation_id or not call_id:
        return
    values = parameters_from_request(params).model_dump()
    definition = getattr(context, "saved_agent_definition", None)
    if definition is not None and not isinstance(definition, SavedAgentDefinition):
        raise TypeError("Saved agent definition must be a server-owned identity")
    values.update(
        saved_agent_id=definition.agent_id if definition is not None else None,
        saved_agent_revision=definition.revision if definition is not None else None,
    )
    async with tenant_context(tenant_id):
        db = await get_database()
        async with write_scope(db, session) as session:
            inserted = await session.scalar(
                text("""
                    INSERT INTO llm_parameter_receipts (
                        usage_event_key, conversation_id, call_id, model_id, temperature, max_tokens,
                        top_p, frequency_penalty, presence_penalty, response_format_type, response_format_sha256,
                        saved_agent_id, saved_agent_revision
                    ) VALUES (
                        :usage_event_key, :conversation_id, :call_id, :model_id, :temperature, :max_tokens,
                        :top_p, :frequency_penalty, :presence_penalty, :response_format_type, :response_format_sha256,
                        :saved_agent_id, :saved_agent_revision
                    ) ON CONFLICT (usage_event_key) DO NOTHING RETURNING usage_event_key
                """),
                {**values, "usage_event_key": usage_event_key, "conversation_id": conversation_id, "call_id": call_id},
            )
            if inserted is None:
                existing = (
                    (
                        await session.execute(
                            text("SELECT * FROM llm_parameter_receipts WHERE usage_event_key=:key"),
                            {"key": usage_event_key},
                        )
                    )
                    .mappings()
                    .one()
                )
                if (
                    existing["conversation_id"] != conversation_id
                    or existing["call_id"] != call_id
                    or any(existing[key] != value for key, value in values.items())
                ):
                    raise ValueError("The provider call already has different retained parameters")


async def retain_parameters(*, tenant_id: str | None, context: Any, usage_event_key: str, params: JsonObject) -> None:
    if tenant_id is None:
        return
    try:
        await record_parameters(tenant_id=tenant_id, context=context, usage_event_key=usage_event_key, params=params)
    except Exception as exc:  # noqa: BLE001 - missing provenance must not change an ordinary chat outcome.
        get_logger().warning(
            "Could not retain LLM parameter provenance",
            data={"usage_event_key": usage_event_key, "error_type": type(exc).__name__},
            exc_info=True,
        )


class FinalRequestReceipt(NamedTuple):
    """The retained receipt of the request whose response answered one execution."""

    parameters: LLMRequestParameters | None
    saved_agent_definition: SavedAgentDefinition | None


async def get_final_request_receipt(
    conversation_id: str, call_id: str, *, session: AsyncSession | None = None
) -> FinalRequestReceipt | None:
    """Read only the unique final successful request for this exact execution, never its children or current agent.

    ``None`` means the execution has no unique final successful request.
    """
    db = await get_database()
    async with session_scope(db, session) as read_session:
        rows = (
            (
                await read_session.execute(
                    text("""
                        SELECT u.created_at,u.agent_id,p.model_id,p.temperature,p.max_tokens,p.top_p,
                               p.frequency_penalty,p.presence_penalty,p.response_format_type,p.response_format_sha256,
                               p.saved_agent_id,p.saved_agent_revision
                        FROM llm_usage_events u
                        LEFT JOIN llm_parameter_receipts p ON p.usage_event_key=u.usage_event_key
                          AND p.conversation_id=u.conversation_id AND p.call_id=u.call_id
                        WHERE u.conversation_id=:conversation_id AND u.call_id=:call_id AND u.success IS TRUE
                        ORDER BY u.created_at DESC LIMIT 2
                    """),
                    {"conversation_id": conversation_id, "call_id": call_id},
                )
            )
            .mappings()
            .all()
        )
    if not rows or (len(rows) == 2 and rows[0]["created_at"] == rows[1]["created_at"]):
        return None
    latest = rows[0]
    parameters = (
        None
        if latest["model_id"] is None
        else LLMRequestParameters.model_validate({key: latest[key] for key in LLMRequestParameters.model_fields})
    )
    definition = (
        SavedAgentDefinition(agent_id=latest["saved_agent_id"], revision=latest["saved_agent_revision"])
        if latest["saved_agent_id"] is not None and latest["saved_agent_id"] == latest["agent_id"]
        else None
    )
    return FinalRequestReceipt(parameters=parameters, saved_agent_definition=definition)


async def get_final_saved_agent_definition(
    conversation_id: str, call_id: str, *, session: AsyncSession | None = None
) -> SavedAgentDefinition | None:
    """Use only the unique final successful request for this exact execution, never its children or current agent."""
    receipt = await get_final_request_receipt(conversation_id, call_id, session=session)
    return receipt.saved_agent_definition if receipt is not None else None


async def get_parameters(
    conversation_id: str, call_id: str | None = None, *, session: AsyncSession | None = None
) -> list[LLMRequestParameters | None]:
    db = await get_database()
    async with session_scope(db, session) as read_session:
        rows = (
            (
                await read_session.execute(
                    text("""
                SELECT p.model_id,p.temperature,p.max_tokens,p.top_p,p.frequency_penalty,p.presence_penalty,
                       p.response_format_type,p.response_format_sha256
                FROM llm_usage_events u
                LEFT JOIN llm_parameter_receipts p ON u.usage_event_key=p.usage_event_key
                WHERE u.success AND u.conversation_id=:conversation_id
                  AND (CAST(:call_id AS text) IS NULL OR u.call_id=:call_id)
                ORDER BY u.created_at,u.id
            """),
                    {"conversation_id": conversation_id, "call_id": call_id},
                )
            )
            .mappings()
            .all()
        )
    return [None if row["model_id"] is None else LLMRequestParameters.model_validate(dict(row)) for row in rows]


async def _read_backfill_page(
    db: Any, *, after: str | None, page_size: int, session: AsyncSession | None = None
) -> Sequence[RowMapping]:
    """Read one snapshot page in its own short-timeout transaction (a joined caller's when ``session`` is given)."""
    cursor_filter = "WHERE usage_event_key > :after" if after is not None else ""
    async with write_scope(db, session) as session:
        await apply_profile(session, TimeoutProfile.MAINTENANCE_PAGE)
        return (
            (
                await session.execute(
                    text(f"""
            WITH page AS MATERIALIZED (
                SELECT usage_event_key,call_id,created_at,jsonb_build_object(
                    'model',params->'model','temperature',params->'temperature','max_tokens',params->'max_tokens',
                    'top_p',params->'top_p','frequency_penalty',params->'frequency_penalty',
                    'presence_penalty',params->'presence_penalty','response_format',params->'response_format'
                ) AS params FROM llm_request_snapshots
                {cursor_filter} ORDER BY usage_event_key LIMIT :page_size
            )
            SELECT p.*,u.conversation_id,u.call_id AS usage_call_id,
                   EXISTS(SELECT 1 FROM conversations c WHERE c.id=u.conversation_id) AS retained
            FROM page p LEFT JOIN LATERAL (
                SELECT conversation_id,call_id FROM llm_usage_events
                WHERE usage_event_key=p.usage_event_key LIMIT 1
            ) u ON true ORDER BY p.usage_event_key
        """),  # noqa: S608  # QRY-5[literal-fragment]: cursor_filter is a fixed clause literal; the cursor value is bound
                    {"after": after, "page_size": page_size},
                )
            )
            .mappings()
            .all()
        )


async def _retain_backfill_rows(
    db: Any, values: list[dict[str, Any]], *, apply: bool, session: AsyncSession | None = None
) -> None:
    """Insert (when ``apply``) and verify one page's projection in a short-timeout transaction."""
    async with write_scope(db, session) as session:
        await apply_profile(session, TimeoutProfile.MAINTENANCE_PAGE)
        if apply:
            await session.execute(
                text("""
                INSERT INTO llm_parameter_receipts (
                    usage_event_key,conversation_id,call_id,model_id,created_at,temperature,max_tokens,top_p,
                    frequency_penalty,presence_penalty,response_format_type,response_format_sha256
                ) SELECT * FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS r(
                    usage_event_key text,conversation_id varchar(255),call_id text,model_id varchar(255),
                    created_at timestamptz,temperature double precision,max_tokens integer,top_p double precision,
                    frequency_penalty double precision,presence_penalty double precision,
                    response_format_type varchar(16),response_format_sha256 char(64)
                ) ON CONFLICT(usage_event_key) DO NOTHING
            """),
                {"rows": json.dumps(values)},
            )
        retained = (
            (
                await session.execute(
                    text("""
            SELECT * FROM llm_parameter_receipts WHERE usage_event_key=ANY(CAST(:keys AS text[]))
        """),
                    {"keys": [row["usage_event_key"] for row in values]},
                )
            )
            .mappings()
            .all()
        )
        by_key = {row["usage_event_key"]: row for row in retained}
        if any(
            (apply or value["usage_event_key"] in by_key)
            and any(
                by_key[value["usage_event_key"]][key] != field for key, field in value.items() if key != "created_at"
            )
            for value in values
        ):
            raise ValueError("Existing retained parameters differ from their historical snapshot")


async def backfill_parameter_page(
    *, after: str | None, page_size: int = 200, apply: bool = False
) -> ParameterBackfillPage:
    """Inspect one indexed page, release source locks, then commit its verified scalar projection."""
    if isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= 1000:
        raise ValueError("page_size must be between 1 and 1000")
    db = await get_database()
    rows = await _read_backfill_page(db, after=after, page_size=page_size)
    # Hash/validate potentially large historical schemas without holding a database connection or lock.
    values = []
    for row in rows:
        if not row["retained"] or row["call_id"] is None or row["call_id"] != row["usage_call_id"]:
            continue
        try:
            parameters = parameters_from_request(row["params"])
        except (ValueError, TypeError, KeyError):
            continue
        values.append(
            {
                **parameters.model_dump(),
                "usage_event_key": row["usage_event_key"],
                "conversation_id": row["conversation_id"],
                "call_id": row["call_id"],
                "created_at": row["created_at"].isoformat(),
            }
        )
    if values:
        await _retain_backfill_rows(db, values, apply=apply)
    return {
        "scanned": len(rows),
        "eligible": len(values),
        "skipped": len(rows) - len(values),
        "applied": apply,
        "next_after": rows[-1]["usage_event_key"] if rows else after,
        "complete": len(rows) < page_size,
    }
