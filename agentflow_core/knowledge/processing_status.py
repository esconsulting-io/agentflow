"""The single persisted knowledge-base processing status (independent of job status)."""

from typing import Any

import sqlalchemy as sa


def get_processing_status(source_config: dict[str, Any]) -> str | None:
    website = source_config.get("website")
    if isinstance(website, dict) and "processing_status" in website:
        raise ValueError("Knowledge-base processing status migration is required")
    status = source_config.get("processing_status")
    if status is not None and (not isinstance(status, str) or status in {"completed", "complete"}):
        raise ValueError("Knowledge-base processing status must use the canonical contract")
    return status if status is None or status.strip() else None


def with_processing_status(source_config: dict[str, Any], status: str | None) -> dict[str, Any]:
    result = {**source_config, "processing_status": status}
    result["processing_status"] = get_processing_status(result)
    return result


async def write_processing_status(session: Any, kb_id: str, status: str | None) -> None:
    """Update the canonical projection within the caller's transaction and lease fence."""
    canonical = get_processing_status({"processing_status": status})
    await session.execute(
        sa.text("""
        UPDATE knowledge_bases SET config = jsonb_set(
            config, '{source_config}',
            COALESCE(NULLIF(config->'source_config', 'null'::jsonb), '{}'::jsonb)
                || jsonb_build_object('processing_status', CAST(:status AS text)), true
        ), updated_at = CURRENT_TIMESTAMP WHERE id = CAST(:kb_id AS uuid)
    """),
        {"kb_id": kb_id, "status": canonical},
    )
