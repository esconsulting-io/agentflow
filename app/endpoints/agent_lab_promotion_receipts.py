"""Receipt fields an Agent Lab promotion records on the promoted agent."""

from __future__ import annotations

from typing import Any


def _promotion_receipt_fields(metadata: dict[str, Any] | None) -> dict[str, Any]:
    initial = metadata.get("initial_configuration") if metadata is not None else None
    origin = metadata.get("agent_lab_origin") if metadata is not None else None
    return {
        "initial_configuration_fingerprint": initial.get("fingerprint") if isinstance(initial, dict) else None,
        **{
            field: origin.get(field) if isinstance(origin, dict) else None
            for field in (
                "validation_run_id",
                "validation_candidate_position",
                "validation_question_count",
                "validation_trials_per_question",
            )
        },
    }
