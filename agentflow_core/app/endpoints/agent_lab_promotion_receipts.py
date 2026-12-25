"""Receipt fields an Agent Lab promotion records on the promoted agent."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, NotRequired, TypedDict


class PromotionReceiptFields(TypedDict):
    initial_configuration_fingerprint: str | None
    validation_run_id: NotRequired[str]
    validation_candidate_position: NotRequired[int]
    validation_question_count: NotRequired[int]
    validation_trials_per_question: NotRequired[int | None]


def promotion_receipt_fields(metadata: Mapping[str, Any]) -> PromotionReceiptFields:
    """The initial configuration a promoted agent records, and the validation an evaluated Lab fork records.

    Copies promoted before initial configurations were retained have none. An unevaluated Lab fork's
    ``agent_lab_origin`` names only its session and candidate, and an evaluation-run adoption records no Lab origin;
    neither carries validation fields.
    """
    initial = metadata.get("initial_configuration")
    fields = PromotionReceiptFields(
        initial_configuration_fingerprint=None if initial is None else initial["fingerprint"]
    )
    origin = metadata.get("agent_lab_origin")
    if origin is not None and "validation_run_id" in origin:
        fields.update(
            validation_run_id=origin["validation_run_id"],
            validation_candidate_position=origin["validation_candidate_position"],
            validation_question_count=origin["validation_question_count"],
            # Recorded only for repeated trials; a single-trial validation omits it.
            validation_trials_per_question=origin.get("validation_trials_per_question"),
        )
    return fields
