"""Declarative extension sections owned by the active installation."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
import math
import re
from typing import Any, Literal
from uuid import UUID

from agentflow_core.connections.store import delete_stored_workspace_connection
from agentflow_core.database.admin_audit_store import record_audit_event_in_session
from agentflow_core.database.connection import require_current_tenant
from agentflow_core.exceptions import ExtensionContributionError
from agentflow_core.installation.contributions import extension_contribution_registry, registering_owner
from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.plugins.scoped_config import ScopedConfigSectionHandler
from agentflow_core.utils.principal_ref import parse_canonical_principal_id

TENANT = ScopeRef(provider="core:settings", scope_type="tenant", scope_id="tenant")
_NAME = re.compile("[a-z][a-z0-9_]{0,63}")
Kind = Literal["text", "long_text", "number", "boolean", "choice", "multiple", "secret"]


@dataclass(frozen=True, slots=True)
class SettingsField:
    name: str
    label: str
    kind: Kind
    options: tuple[str, ...] = ()
    default: str | bool | int | float | tuple[str, ...] | None = None

    def problem(self, value: Any) -> str | None:
        match self.kind:
            case "text" | "long_text" | "secret":
                if not isinstance(value, str) or "\x00" in value:
                    return "Enter text."
            case "number":
                if type(value) is not int and (type(value) is not float or not math.isfinite(value)):
                    return "Enter a finite number."
            case "boolean":
                if type(value) is not bool:
                    return "Choose yes or no."
            case "choice":
                if value not in self.options:
                    return "Choose one of the available options."
            case "multiple":
                if (
                    not isinstance(value, list)
                    or any(v not in self.options for v in value)
                    or len(set(value)) != len(value)
                ):
                    return "Choose distinct available options."
            case _:
                return "Unknown field type."
        return None

    def initial(self) -> Any:
        return list(self.default) if isinstance(self.default, tuple) else self.default


@dataclass(frozen=True, slots=True)
class SettingsSection:
    name: str
    title: str
    fields: tuple[SettingsField, ...]
    allow_scopes: bool = False


class SettingsHandler(ScopedConfigSectionHandler):
    allow_implicit_removal = False

    def __init__(self, owner: str, definition: SettingsSection):
        self.owner = owner
        self.definition = definition
        self.section = definition.name
        self.fields = {f.name: f for f in definition.fields}

    def credential_provider(self, scope: ScopeRef) -> str:
        identity = json.dumps([self.owner, self.section, scope.provider, scope.scope_type, scope.scope_id])
        return "extension_settings:" + sha256(identity.encode()).hexdigest()

    def problems(self, values: dict[str, Any]) -> dict[str, str]:
        errors = {}
        for key, value in values.items():
            field = self.fields.get(key)
            if field is None:
                continue
            if field.kind == "secret":
                if (
                    not isinstance(value, dict)
                    or set(value) != {"ref"}
                    or not isinstance(value["ref"], str)
                    or not re.fullmatch("[a-f0-9]{32}", value["ref"])
                ):
                    errors[key] = "Replace or clear this credential."
            elif problem := field.problem(value):
                errors[key] = problem
        return errors

    def validate(self, *, scope: ScopeRef, value: Any) -> None:
        if scope != TENANT and not self.definition.allow_scopes:
            raise ValueError("This section only accepts tenant settings")
        if not isinstance(value, dict) or self.problems(value):
            raise ValueError("Invalid extension settings")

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
        del old, request_id, reason
        if new is None:
            if user_id is None:
                raise ValueError("Clearing extension settings requires an identified actor")
            await delete_stored_workspace_connection(session, provider_id=self.credential_provider(scope))
            await record_audit_event_in_session(
                session,
                tenant_name=require_current_tenant("Extension settings require a bound tenant"),
                actor_user_id=user_id,
                actor_principal_kind=parse_canonical_principal_id(user_id).kind
                if user_id.startswith("afp:v1:")
                else "human",
                action="extension_settings.clear",
                resource_type="extension_settings",
                resource_id=self.section,
                before={"scope": scope.model_dump()},
                after=None,
            )
        elif session.info.get("extension_settings_writer") is not self:
            raise ValueError("Edit declared sections through extension settings")
        return ()

    async def deliver(self, db: Any, changes: tuple[UUID, ...]) -> None:
        pass


def sections() -> dict[str, SettingsHandler]:
    return {
        k: h
        for k, h in extension_contribution_registry.scoped_config_sections().items()
        if isinstance(h, SettingsHandler)
    }


def register_settings_section(section: SettingsSection) -> None:
    """Declare an immutable section during the extension's register callback."""
    owner = registering_owner.get()
    if owner is None:
        raise ExtensionContributionError("Declare settings inside register()")
    if (
        not _NAME.fullmatch(section.name)
        or not section.title.strip()
        or type(section.allow_scopes) is not bool
        or not isinstance(section.fields, tuple)
        or not section.fields
    ):
        raise ExtensionContributionError("Invalid settings section")
    handler = SettingsHandler(owner, section)
    if len(handler.fields) != len(section.fields):
        raise ExtensionContributionError("Duplicate setting name")
    for f in section.fields:
        if (
            not _NAME.fullmatch(f.name)
            or not f.label.strip()
            or f.kind not in ("text", "long_text", "number", "boolean", "choice", "multiple", "secret")
            or not isinstance(f.options, tuple)
            or any(not isinstance(v, str) or not v.strip() for v in f.options)
            or len(set(f.options)) != len(f.options)
            or bool(f.options) != (f.kind in ("choice", "multiple"))
            or f.default is not None
            and (f.kind == "secret" or isinstance(f.default, list) or f.problem(f.initial()))
        ):
            raise ExtensionContributionError(f"Invalid setting {f.name}")
    extension_contribution_registry.register_scoped_config_section(handler)
