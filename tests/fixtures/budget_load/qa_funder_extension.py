"""Minimal extension whose tenant funder is owned by the extension.

Modelled on Fabrikam's budget contributions: runtime-session principals are
authenticated by the extension, the unscoped tenant is funded by an
extension-provider tenant subject under an extension policy template, and the
extension advertises no user/team guardrails. The runtime token is
``qa:<tenant>:<user>`` so a lab harness can mint sessions without an IdP.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from agentflow_core.budget import BudgetContext, BudgetGuardrailIdentity, BudgetSubject
from agentflow_core.budget.policy import BudgetPolicyDocument
from agentflow_core.extensions import (
    AgentFlowExtension,
    register_budget_guardrail_identity_contributor,
    register_budget_policy_template_default,
    register_budget_primary_context_provider,
)
from agentflow_core.plugins import AuthPrincipal, ScopePath
from agentflow_core.plugins.registry import register_runtime_auth_provider

PROVIDER_ID = "qa-funder"
POLICY_TEMPLATE_ID = "qa-funder-tenant"
POLICY_DEFAULT = BudgetPolicyDocument(monthly_cap_usd=Decimal("40"), user_budget_enabled=False)


class QaRuntimeAuthProvider:
    async def authenticate(
        self,
        *,
        token: str | None,
        headers: Mapping[str, str] | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> AuthPrincipal | None:
        _ = headers, metadata
        prefix, _, rest = (token or "").partition(":")
        tenant, _, user = rest.partition(":")
        if prefix != "qa" or not tenant.startswith("budget_lab_") or not user or ":" in user:
            return None
        return AuthPrincipal(
            provider=PROVIDER_ID,
            issuer="https://qa-funder.invalid/",
            subject=user,
            principal_type="user",
            tenant_name=tenant,
            display_name=user,
            scopes=(),
        )


async def resolve_qa_budget_context(
    *,
    principal: AuthPrincipal,
    tenant_name: str,
    scope_path: ScopePath | None,
) -> BudgetContext:
    _ = principal, scope_path
    tenant = BudgetSubject(provider=PROVIDER_ID, subjectType="tenant", subjectId=tenant_name, displayName=tenant_name)
    return BudgetContext(
        provider=PROVIDER_ID,
        funderSubject=tenant,
        attributionSubject=tenant,
        policyTemplateId=POLICY_TEMPLATE_ID,
        enabledGuardrailKinds=(),
    )


async def resolve_no_guardrails(*, principal: AuthPrincipal, budget_context: BudgetContext) -> BudgetGuardrailIdentity:
    _ = principal
    return BudgetGuardrailIdentity.resolved_empty(budget_context.funder_subject, source_version="qa-funder/v1")


def register() -> None:
    register_runtime_auth_provider(PROVIDER_ID, QaRuntimeAuthProvider())
    register_budget_primary_context_provider(resolve_qa_budget_context)
    register_budget_guardrail_identity_contributor(resolve_no_guardrails)
    register_budget_policy_template_default(POLICY_TEMPLATE_ID, POLICY_DEFAULT)


extension = AgentFlowExtension(id="qa-funder", version="1.0.0", register=register)
