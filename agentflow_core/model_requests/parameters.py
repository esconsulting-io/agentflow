"""Content-free, per-provider-call parameters retained with the owning conversation."""

import hashlib
import json
from typing import Any, Literal, TypedDict

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.context.saved_agent_definition import SavedAgentDefinition
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.model_requests.response_formats import validate_response_format
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.utils.db_session import write_scope
from agentflow_core.utils.json_types import JsonObject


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
