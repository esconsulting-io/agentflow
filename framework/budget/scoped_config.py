"""Budget-owned validation, transactional audit and durable scoped admission synchronization."""

import json
from typing import Any
from uuid import UUID

from framework.budget.audit import audit_budget_change
from framework.budget.contributed_context import validate_scoped_budget_definition
from framework.extensions.scoped_config import ScopedConfigSectionHandler
from framework.plugins.contracts import ScopeRef


class BudgetScopedConfigSection(ScopedConfigSectionHandler):
    section = "budget"

    def validate(self, *, scope: ScopeRef, value: Any) -> None:
        validate_scoped_budget_definition(provider=scope.provider, scope_type=scope.scope_type, document=value)

    async def prepare(
        self,
        session: Any,
        *,
        scope: ScopeRef,
        user_id: str | None,
        old: Any,
        new: Any,
        request_id: str | None,
        reason: str,
    ) -> tuple[UUID, ...]:
        if user_id is None:
            raise ValueError("Budget changes require an identified actor")
        await audit_budget_change(
            session,
            resource_type="scoped_budget",
            resource_id=json.dumps([scope.provider, scope.scope_type, scope.scope_id]),
            actor_id=user_id,
            request_id=request_id,
            reason=reason,
            old_value=old,
            new_value=new,
        )
        from framework.budget.funder_policy_changes import prepare_scoped_cap_changes_in_session

        return await prepare_scoped_cap_changes_in_session(
            session,
            scope=scope,
            document=new or {},
            actor=user_id,
            reason=reason,
        )

    async def deliver(self, db: Any, changes: tuple[UUID, ...]) -> None:
        if not changes:
            return
        from framework.budget.funder_authority import AuthorityUnavailable
        from framework.budget.funder_policy_changes import deliver_funder_policy_change
        from framework.budget.funder_runtime import runtime_authority

        try:
            authority = runtime_authority()
            for change_id in changes:
                await deliver_funder_policy_change(db.async_session_factory, authority, change_id=change_id)
        except AuthorityUnavailable as exc:
            raise AuthorityUnavailable(
                "Scoped budget saved; admission synchronization is pending automatic retry"
            ) from exc


budget_scoped_config_section = BudgetScopedConfigSection()
