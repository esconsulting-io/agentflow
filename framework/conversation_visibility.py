"""Immutable authorization for one selected-target conversation read."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ConversationReadVisibility:
    tenant_name: str
    # None means authorized tenant-wide access; an empty tuple means no accounts.
    scope_partition_keys: tuple[str, ...] | None

    def require_tenant(self, tenant_name: str | None) -> None:
        if tenant_name != self.tenant_name:
            raise PermissionError("Conversation visibility does not match the authenticated tenant.")
