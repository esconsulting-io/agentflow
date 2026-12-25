"""Turn limits and the checkpoint format used when resuming delegated and approved work."""

from __future__ import annotations

from collections.abc import Mapping
import dataclasses
from typing import cast

# Bounds completion-boundary rechecks for external input that lands after the
# turn's top-of-loop input poll.
_COMPLETION_CONTINUATION_RECHECK_LIMIT = 3


@dataclasses.dataclass
class TurnBudget:
    """Owns the mutable turn cap for one agent run.

    ``base_max_turns`` is the caller/config contract. Extensions are named and
    bounded here so the loop has one place to answer "how many turns remain?"
    and one audit payload for why the effective cap moved.
    """

    base_max_turns: int
    response_guardrail_extension_limit: int = 0
    completion_continuation_recheck_limit: int = _COMPLETION_CONTINUATION_RECHECK_LIMIT
    response_guardrail_extensions_granted: int = 0
    completion_continuation_rechecks: int = 0
    completion_continuation_extensions_granted: int = 0
    # Historical checkpoint field; ordinary messages never grant reply-specific extensions.
    parent_reply_extensions_granted: int = 0

    @property
    def enabled(self) -> bool:
        return self.base_max_turns > 0

    @property
    def effective_max_turns(self) -> int:
        return (
            self.base_max_turns
            + self.response_guardrail_extensions_granted
            + self.completion_continuation_extensions_granted
            + self.parent_reply_extensions_granted
        )

    @property
    def parent_reply_extension_limit(self) -> int:
        if not self.enabled:
            return 0
        return max(self.base_max_turns // 2, 1)

    def remaining_turns(self, turn: int) -> int:
        return max(self.effective_max_turns - turn, 0)

    def has_turn_available(self, turn: int) -> bool:
        return self.remaining_turns(turn) > 0

    def is_exhausted(self, turn: int) -> bool:
        return self.enabled and turn >= self.effective_max_turns

    def grant_response_guardrail_extension(self) -> bool:
        if not self.enabled or self.response_guardrail_extensions_granted >= self.response_guardrail_extension_limit:
            return False
        self.response_guardrail_extensions_granted += 1
        return True

    def can_recheck_completion_continuation(self) -> bool:
        return self.completion_continuation_rechecks < self.completion_continuation_recheck_limit

    def record_completion_continuation_recheck(self, turn: int) -> None:
        self.completion_continuation_rechecks += 1
        if self.is_exhausted(turn):
            self.completion_continuation_extensions_granted += 1

    def to_audit_dict(self, *, turn: int) -> dict[str, int]:
        return {
            "base_max_turns": self.base_max_turns,
            "effective_max_turns": self.effective_max_turns,
            "remaining_turns": self.remaining_turns(turn),
            "response_guardrail_extensions_granted": self.response_guardrail_extensions_granted,
            "response_guardrail_extension_limit": self.response_guardrail_extension_limit,
            "completion_continuation_rechecks": self.completion_continuation_rechecks,
            "completion_continuation_recheck_limit": self.completion_continuation_recheck_limit,
            "completion_continuation_extensions_granted": self.completion_continuation_extensions_granted,
            "parent_reply_extensions_granted": self.parent_reply_extensions_granted,
            "parent_reply_extension_limit": self.parent_reply_extension_limit,
        }


_TURN_CHECKPOINT_STATE_FIELDS = {
    "turn": int,
    "response_guardrail_attempts": int,
    "generation_repair_attempts": int,
    "empty_response_retries": int,
    "artifact_contract_repaired": bool,
    "continue_after_parent_message_reply": bool,
    "forced_final_attempts": int,
    "forced_final_attempt_limit": int,
    "forced_final_empty_retries": int,
    "forced_final_guardrail_retries": int,
}


def parse_turn_budget_checkpoint(checkpoint: Mapping[str, int | bool]) -> tuple[TurnBudget, dict[str, int | bool]]:
    if not isinstance(checkpoint, Mapping):
        raise ValueError("Invalid native turn-budget checkpoint fields")
    budget_fields = {item.name for item in dataclasses.fields(TurnBudget)}
    audit_fields = budget_fields | {"effective_max_turns", "remaining_turns", "parent_reply_extension_limit"}
    state_fields = _TURN_CHECKPOINT_STATE_FIELDS
    version = checkpoint.get("version")
    # Checkpoints before version 4 were written while agents could reflect. Their reflection counters are
    # validated and not restored; reflection turns already granted stay part of the base cap.
    reflection_fields: dict[str, type] = (
        {
            "effective_reflection": bool,
            "reflection_attempts": int,
            "reflection_extensions_granted": int,
            "reflection_extension_limit": int,
        }
        if version in (1, 2, 3)
        else {}
    )
    legacy_fields = dict(reflection_fields)
    if version in (1, 2, 3, 4):
        # Checkpoints before version 5 also stored turn-level stream retry counters, validated and not restored.
        legacy_fields.update({"turn_stream_retries": int, "total_turn_stream_retries": int})
    if version == 2:
        # Version 2 checkpoints also stored a private artifact-repair flag.
        legacy_fields["generated_artifact_repair_pending"] = bool
    if version in (1, 2, 3, 4, 5):
        # Checkpoints before version 6 also stored a one-shot budget-warning flag, validated and not restored.
        legacy_fields["turn_budget_warning_injected"] = bool
    if set(checkpoint) != audit_fields | set(state_fields) | set(legacy_fields) | {"version"}:
        raise ValueError("Invalid native turn-budget checkpoint fields")
    for name in audit_fields | {"version"}:
        if type(checkpoint[name]) is not int or checkpoint[name] < 0:
            raise ValueError("Native turn-budget counters must be non-negative integers")
    for name, expected_type in {**state_fields, **legacy_fields}.items():
        value = checkpoint[name]
        if type(value) is not expected_type or (expected_type is int and value < 0):
            raise ValueError("Invalid native turn-state counter")
    # Versions 5 and 6 represent a first-round pre-output refund at turn zero; earlier formats require turn >= 1.
    if version not in (1, 2, 3, 4, 5, 6) or (checkpoint["turn"] == 0 and version not in (5, 6)):
        raise ValueError("Invalid native turn-budget checkpoint version or model round")
    reflection_turns = 0
    # A legacy base cap absorbs its granted reflection turns, so the fields derived from the stored base differ.
    legacy_base_fields = {"base_max_turns", "parent_reply_extension_limit"} if reflection_fields else set()
    if reflection_fields:
        reflection_turns = cast(int, checkpoint["reflection_extensions_granted"])
        if reflection_turns > cast(int, checkpoint["reflection_extension_limit"]):
            raise ValueError("Native turn-budget checkpoint exceeds its admitted policy")
    budget = TurnBudget(
        **{name: checkpoint[name] for name in budget_fields if name != "base_max_turns"},
        base_max_turns=cast(int, checkpoint["base_max_turns"]) + reflection_turns,
    )
    if (
        not budget.enabled
        or checkpoint["turn"] > budget.effective_max_turns
        or budget.response_guardrail_extensions_granted > budget.response_guardrail_extension_limit
        or budget.completion_continuation_rechecks > budget.completion_continuation_recheck_limit
        or budget.completion_continuation_extensions_granted > budget.completion_continuation_rechecks
        or budget.parent_reply_extensions_granted > budget.parent_reply_extension_limit
        or checkpoint["forced_final_attempts"] > checkpoint["forced_final_attempt_limit"]
        or checkpoint["forced_final_empty_retries"] > checkpoint["forced_final_attempts"]
        or checkpoint["forced_final_guardrail_retries"] > budget.response_guardrail_extension_limit
        or {
            name: value
            for name, value in budget.to_audit_dict(turn=cast(int, checkpoint["turn"])).items()
            if name not in legacy_base_fields
        }
        != {name: checkpoint[name] for name in audit_fields if name not in legacy_base_fields}
    ):
        raise ValueError("Native turn-budget checkpoint exceeds its admitted policy")
    return budget, {name: checkpoint[name] for name in state_fields}
