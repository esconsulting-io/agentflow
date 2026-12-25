"""Tenant-bound reads and atomic edits of one extension section."""

from __future__ import annotations

from dataclasses import asdict
import json
from typing import Any
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.connections.store import (
    delete_stored_workspace_connection,
    open_connection_secret,
    save_workspace_secret,
    workspace_connections,
)
from agentflow_core.database.admin_audit_store import record_audit_event_in_session
from agentflow_core.database.connection import require_current_tenant, tenant_session_scope, tenant_write_scope
from agentflow_core.extension_settings import TENANT, SettingsHandler, SettingsSection, sections
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.scoping.scoped_config_override_service import ScopedConfigConflictError, ScopedConfigOverrideService
from agentflow_core.utils.json_merge import merge_json_objects


async def _bundles(session: AsyncSession, providers: tuple[str, ...]) -> dict[str, dict[str, Any]]:
    return {
        row.provider_id: json.loads(open_connection_secret(row))
        for row in await workspace_connections(session, provider_ids=providers)
        if row.external_account_id == "workspace" and row.status == "active"
    }


async def read_settings(section: SettingsSection, *, path: tuple[ScopeRef, ...] = ()) -> dict[str, Any]:
    """Read a fresh snapshot for a registered declaration and a trusted, resolved root-to-leaf path."""
    require_current_tenant("Extension settings require a bound tenant")
    handler = sections().get(section.name)
    if handler is None or handler.definition is not section:
        raise ValueError("Unregistered settings declaration")
    service = ScopedConfigOverrideService()
    async with tenant_session_scope(None) as session:
        tenant = await service.get_override(**TENANT.model_dump(), session=session)
        rows = [tenant] if tenant else []
        if path and section.allow_scopes:
            rows.extend(await service.list_overrides_for_path(provider=path[0].provider, path=path, session=session))
        result = {f.name: f.initial() for f in section.fields if f.default is not None}
        sources = {}
        for row in rows:
            values = row.override_document.get(section.name, {})
            if not isinstance(values, dict):
                raise ValueError(f"Invalid saved settings for {section.name}")
            if problems := handler.problems(values):
                raise ValueError(f"Invalid saved settings for {section.name}.{next(iter(problems))}")
            values = {k: v for k, v in values.items() if k in handler.fields}
            result = merge_json_objects(result, values)
            for key in values:
                if handler.fields[key].kind == "secret":
                    sources[key] = handler.credential_provider(
                        ScopeRef(provider=row.provider, scope_type=row.scope_type, scope_id=row.scope_id)
                    )
        if sources:
            bundles = await _bundles(session, tuple(set(sources.values())))
            for key, provider in sources.items():
                entry = bundles.get(provider, {}).get(key)
                if not entry or entry["ref"] != result[key]["ref"]:
                    raise ValueError(f"Stored credential unavailable for {section.name}.{key}. Reload settings.")
                result[key] = entry["value"]
        return result


async def describe_settings(scope: ScopeRef, *, parents: tuple[ScopeRef, ...] = ()) -> dict[str, Any]:
    require_current_tenant("Extension settings require a bound tenant")
    handlers = [h for h in sections().values() if scope == TENANT or h.definition.allow_scopes]
    if not handlers:
        return {"version": 0, "sections": []}
    service = ScopedConfigOverrideService()
    row = await service.get_override(**scope.model_dump())
    ancestors = []
    if scope != TENANT:
        tenant = await service.get_override(**TENANT.model_dump())
        if tenant:
            ancestors.append(tenant)
        if parents:
            ancestors.extend(await service.list_overrides_for_path(provider=scope.provider, path=parents))
    items = []
    for handler in handlers:
        values = row.override_document.get(handler.section, {}) if row else {}
        errors = handler.problems(values) if isinstance(values, dict) else {"": "Replace the invalid section."}
        if not isinstance(values, dict):
            values = {}
        secrets = {k: k in values and k not in errors for k, f in handler.fields.items() if f.kind == "secret"}
        inherited = {}
        for ancestor in ancestors:
            saved = ancestor.override_document.get(handler.section, {})
            if isinstance(saved, dict):
                inherited = merge_json_objects(inherited, {k: v for k, v in saved.items() if k in handler.fields})
        items.append(
            {
                **asdict(handler.definition),
                "values": {k: v for k, v in values.items() if k not in secrets},
                "secret_set": secrets,
                "removed": [key for key in values if key not in handler.fields],
                "inherited": {k: v for k, v in inherited.items() if k not in secrets},
                "inherited_secret_set": [key for key in secrets if key in inherited],
                "errors": errors,
            }
        )
    return {"version": row.lock_version if row else 0, "sections": items}


class InvalidSettings(ValueError):
    def __init__(self, errors: dict[str, str]):
        self.errors = errors
        super().__init__("Check the highlighted fields.")


async def save_settings(
    handler: SettingsHandler, scope: ScopeRef, version: int, changes: dict[str, Any], actor: AuthenticatedPrincipal
) -> int:
    tenant = require_current_tenant("Extension settings require a bound tenant")
    if actor.tenant_name != tenant or (scope != TENANT and not handler.definition.allow_scopes):
        raise ValueError("Unavailable settings")
    service = ScopedConfigOverrideService()
    provider = handler.credential_provider(scope)
    async with tenant_write_scope(None) as session:
        row = await service.get_override(**scope.model_dump(), session=session)
        if version != (row.lock_version if row else 0):
            raise ScopedConfigConflictError("Reload before saving")
        document = dict(row.override_document) if row else {}
        previous = document.get(handler.section, {})
        values = dict(previous) if isinstance(previous, dict) else {}
        errors = {}
        updates = {}
        for key, value in changes.items():
            field = handler.fields.get(key)
            if field is None and not (key in values and value is None):
                raise ValueError("Unknown field")
            if value is None:
                values.pop(key, None)
                updates[key] = None
            elif field is not None and (problem := field.problem(value)):
                errors[key] = problem
            elif field is not None and field.kind == "secret":
                if value:
                    ref = uuid4().hex
                    values[key] = {"ref": ref}
                    updates[key] = {"ref": ref, "value": value}
            else:
                values[key] = value
        errors.update(handler.problems(values))
        if errors:
            raise InvalidSettings(errors)
        document[handler.section] = values
        session.info["extension_settings_writer"] = handler
        saved = await service.upsert_override(
            **scope.model_dump(),
            override_document=document,
            expected_lock_version=version,
            display_name=row.display_name if row else None,
            user_id=actor.user_id,
            session=session,
        )
        if updates:
            bundle = (await _bundles(session, (provider,))).get(provider, {})
            for key, entry in updates.items():
                if entry is None:
                    bundle.pop(key, None)
                else:
                    bundle[key] = entry
            if bundle:
                await save_workspace_secret(
                    session,
                    provider_id=provider,
                    auth_method="api_key",
                    label=handler.section,
                    secret=json.dumps(bundle).encode(),
                    secret_hints=None,
                    saved_by=actor.user_id,
                )
            else:
                await delete_stored_workspace_connection(session, provider_id=provider)
        await record_audit_event_in_session(
            session,
            tenant_name=tenant,
            actor_user_id=actor.user_id,
            actor_principal_kind=actor.principal_kind,
            action="extension_settings.update",
            resource_type="extension_settings",
            resource_id=handler.section,
            before={"version": version},
            after={"version": saved.lock_version, "scope": scope.model_dump(), "fields": sorted(changes)},
        )
        return saved.lock_version
