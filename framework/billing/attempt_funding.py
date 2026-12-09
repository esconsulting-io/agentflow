"""Immutable call-time funding evidence; independent of the admission authority."""

from dataclasses import replace
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from framework.billing.llm_usage_outbox import LlmUsageOutboxPayload
from framework.budget.context import BudgetContext
from framework.budget.identity import BudgetPeriod, canonical_budget_subject_key_for
from framework.budget.principals import is_chat_bot_principal
from framework.budget.run_budget import RunBudget
from framework.identity.principal import parse_canonical_principal_id
from framework.utils.validation import is_exact_str


class AttemptFundingEvidence(BaseModel):
    """Keep business attribution separate from the fund that admitted an attempt.

    No hierarchy lookup or policy read belongs here. The extension has already
    resolved the trusted context. Missing context is explicitly unscoped, never
    inferred from the current account hierarchy during delivery or reporting.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    tenant_id: str = Field(min_length=1, strict=True)
    captured_at: AwareDatetime
    context: BudgetContext | None
    user_id: str | None = Field(default=None, strict=True)
    principal_type: Literal["human", "service", "system"]
    run_budget: RunBudget | None = None

    @field_validator("tenant_id", "user_id")
    @classmethod
    def exact_identity(cls, value: str | None) -> str | None:
        if value is not None and not is_exact_str(value):
            raise ValueError("attempt identity must be nonempty and unpadded")
        return value

    @model_validator(mode="after")
    def _validate_charged_principal(self) -> "AttemptFundingEvidence":
        if self.context is None or self.context.charged_principal_id is None:
            return self

        charged = parse_canonical_principal_id(self.context.charged_principal_id)
        if (
            not is_chat_bot_principal(charged.user_id, tenant_id=self.tenant_id)
            or charged.user_id != self.user_id
            or self.principal_type != "service"
        ):
            raise ValueError("Charged chat bot identity does not match captured tenant funding")
        return self

    def attribute(self, event: LlmUsageOutboxPayload) -> LlmUsageOutboxPayload:
        return replace(event, **self.usage_identity_for_tenant(event.tenant_name))

    def usage_identity_for_tenant(self, tenant_id: str) -> dict[str, Any]:
        """Apply captured identity before constructing a usage receipt once."""
        if tenant_id != self.tenant_id:
            raise ValueError("Attempt funding tenant does not match usage tenant")
        return self._usage_identity()

    def matches(self, event: LlmUsageOutboxPayload) -> bool:
        """Compare captured attribution without reconstructing a validated receipt.

        The usage boundary has already validated the whole event. Only the
        captured identity changes during attribution; pricing, quantities and
        receipt metadata must not be decoded/normalized again to compare it.
        """
        return event.tenant_name == self.tenant_id and all(
            getattr(event, key) == value for key, value in self._usage_identity().items()
        )

    def _usage_identity(self) -> dict[str, Any]:
        identity = {"user_id": self.user_id, "principal_type": self.principal_type}
        context = self.context
        if context is None:
            return dict(
                identity,
                budget_provider=None,
                budget_subject_type=None,
                budget_subject_id=None,
                budget_subject_key=None,
                attribution_provider=None,
                attribution_subject_type=None,
                attribution_subject_id=None,
                attribution_subject_key=None,
                budget_period_start=None,
                budget_reporting_lineage=None,
                budget_context_snapshot=None,
            )
        funder = context.funder_subject
        attribution = context.effective_attribution_subject
        return dict(
            identity,
            budget_provider=context.provider,
            budget_subject_type=funder.subject_type,
            budget_subject_id=funder.subject_id,
            budget_subject_key=canonical_budget_subject_key_for(funder, context_provider=context.provider),
            attribution_provider=attribution.provider,
            attribution_subject_type=attribution.subject_type,
            attribution_subject_id=attribution.subject_id,
            attribution_subject_key=canonical_budget_subject_key_for(attribution, context_provider=context.provider),
            budget_period_start=BudgetPeriod.from_instant(self.captured_at).period_start.isoformat(),
            budget_reporting_lineage=[ref.model_dump(mode="json", by_alias=True) for ref in context.reporting_lineage],
            budget_context_snapshot=context.model_dump(mode="json", by_alias=True),
        )
