"""A section and its write-only credential share one tenant transaction and version."""

import asyncio
from dataclasses import replace
from decimal import Decimal
import json

import pytest
import sqlalchemy as sa

from agentflow_core.budget.contributions import (
    ScopedBudgetFundingDefinition,
    register_scoped_budget_definition_validator,
    register_scoped_budget_funding_resolver,
    restore_budget_contributions,
    snapshot_budget_contributions,
)
from agentflow_core.connections.key_provider import get_key_provider
from agentflow_core.database.connection import tenant_context, tenant_session_scope, tenant_write_scope
from agentflow_core.extension_settings import TENANT, sections
from agentflow_core.extensions import ScopeRef, SettingsField, SettingsSection, read_settings, register_settings_section
from agentflow_core.installation.contributions import extension_contribution_registry, registering_owner
from agentflow_core.plugins.budget_context import BudgetSubject
from agentflow_core.scoping.extension_settings import InvalidSettings, describe_settings, save_settings
from agentflow_core.scoping.scoped_config_override_service import ScopedConfigConflictError, ScopedConfigOverrideService
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture
def declaration(monkeypatch):
    monkeypatch.setenv("ENCRYPTION_KEY", "a3" * 32)
    get_key_provider.cache_clear()
    snapshot = extension_contribution_registry.snapshot()
    token = registering_owner.set("example")
    section = SettingsSection(
        "crm_sync",
        "Sync",
        (
            SettingsField("frequency", "Frequency", "choice", ("hourly", "daily"), "daily"),
            SettingsField("key", "API key", "secret"),
        ),
        allow_scopes=True,
    )
    try:
        register_settings_section(section)
        yield section
    finally:
        registering_owner.reset(token)
        extension_contribution_registry.restore(snapshot)
        get_key_provider.cache_clear()


async def test_concurrent_secret_edit_and_tenant_isolation(declaration, owned_tenant, disposable_processing_tenant):
    actor = authenticated_principal_fixture(user_id="admin", tenant_name=owned_tenant)
    handler = sections()[declaration.name]
    service = ScopedConfigOverrideService()
    opaque = {"other": {"keep": [None, False]}}
    await service.upsert_override(**TENANT.model_dump(), override_document=opaque)
    with pytest.raises(InvalidSettings) as rejected:
        await save_settings(handler, TENANT, 1, {"frequency": "banana", "key": "must-not-leak"}, actor)
    assert rejected.value.errors == {"frequency": "Choose one of the available options."}
    edits = [{"frequency": "daily", "key": "daily-private"}, {"frequency": "hourly", "key": "hourly-private"}]
    outcomes = await asyncio.gather(
        *(save_settings(handler, TENANT, 1, edit, actor) for edit in edits), return_exceptions=True
    )
    assert sum(isinstance(item, ScopedConfigConflictError) for item in outcomes) == 1, outcomes
    winner = edits[outcomes.index(2)]
    assert await read_settings(declaration) == winner
    with pytest.raises(ValueError, match="Unregistered"):
        await read_settings(replace(declaration))
    async with tenant_context(disposable_processing_tenant):
        assert await read_settings(declaration) == {"frequency": "daily"}
    row = await service.get_override(**TENANT.model_dump())
    assert row and row.override_document["other"] == opaque["other"]
    view = await describe_settings(TENANT)
    item = next(s for s in view["sections"] if s["name"] == declaration.name)
    assert item["secret_set"] == {"key": True}
    assert item["values"] == {"frequency": winner["frequency"]}
    async with tenant_session_scope(None) as session:
        events = (
            await session.execute(
                sa.text("SELECT before,after FROM admin_audit_events WHERE action='extension_settings.update'")
            )
        ).all()
    assert len(events) == 1
    assert "private" not in json.dumps([view, row.override_document, *events[0]])
    await save_settings(handler, TENANT, 2, {"key": ""}, actor)
    child = ScopeRef(provider="demo", scope_type="site", scope_id="one")
    await save_settings(handler, child, 0, {"frequency": "hourly"}, actor)
    assert await read_settings(declaration, path=(child,)) == {**winner, "frequency": "hourly"}
    child_view = (await describe_settings(child))["sections"][0]
    assert child_view["inherited"] == {"frequency": winner["frequency"]}
    assert child_view["inherited_secret_set"] == ["key"]
    assert "private" not in json.dumps(child_view)
    await save_settings(handler, TENANT, 3, {"key": None}, actor)
    assert await read_settings(declaration) == {"frequency": winner["frequency"]}


async def test_failed_encryption_rolls_back_settings(declaration, owned_tenant, monkeypatch):
    actor = authenticated_principal_fixture(user_id="admin", tenant_name=owned_tenant)
    monkeypatch.delenv("ENCRYPTION_KEY")
    with pytest.raises(ValueError, match="ENCRYPTION_KEY"):
        await save_settings(sections()[declaration.name], TENANT, 0, {"frequency": "hourly", "key": "private"}, actor)
    assert (await describe_settings(TENANT))["version"] == 0
    assert await read_settings(declaration) == {"frequency": "daily"}


async def test_uninstall_and_changed_choices_preserve_data_until_repaired(declaration, owned_tenant):
    actor = authenticated_principal_fixture(user_id="admin", tenant_name=owned_tenant)
    handler = sections()[declaration.name]
    await save_settings(handler, TENANT, 0, {"frequency": "daily", "key": "kept-secret"}, actor)
    unloaded = extension_contribution_registry.snapshot()
    del unloaded.scoped_config_sections[declaration.name]
    extension_contribution_registry.restore(unloaded)
    assert all(item["name"] != declaration.name for item in (await describe_settings(TENANT))["sections"])
    with pytest.raises(ValueError, match="Unregistered"):
        await read_settings(declaration)

    revised = replace(
        declaration, fields=(replace(declaration.fields[0], options=("hourly",), default=None), declaration.fields[1])
    )
    register_settings_section(revised)
    view = await describe_settings(TENANT)
    item = next(section for section in view["sections"] if section["name"] == revised.name)
    assert item["values"] == {"frequency": "daily"}
    assert item["errors"] == {"frequency": "Choose one of the available options."}
    with pytest.raises(ValueError, match=r"^Invalid saved settings for crm_sync\.frequency$"):
        await read_settings(revised)
    with pytest.raises(InvalidSettings) as rejected:
        await save_settings(sections()[revised.name], TENANT, 1, {"key": "ignored"}, actor)
    assert rejected.value.errors == item["errors"]
    await save_settings(sections()[revised.name], TENANT, 1, {"frequency": "hourly"}, actor)
    assert await read_settings(revised) == {"frequency": "hourly", "key": "kept-secret"}


async def test_removed_field_can_be_kept_or_removed_while_other_fields_change(declaration, owned_tenant):
    actor = authenticated_principal_fixture(user_id="admin", tenant_name=owned_tenant)
    await save_settings(sections()[declaration.name], TENANT, 0, {"frequency": "hourly"}, actor)
    unloaded = extension_contribution_registry.snapshot()
    del unloaded.scoped_config_sections[declaration.name]
    extension_contribution_registry.restore(unloaded)
    revised = replace(declaration, fields=declaration.fields[1:])
    register_settings_section(revised)
    assert await read_settings(revised) == {}
    handler = sections()[revised.name]
    await save_settings(handler, TENANT, 1, {"key": "new-secret"}, actor)
    assert await read_settings(revised) == {"key": "new-secret"}
    item = (await describe_settings(TENANT))["sections"][0]
    assert item["values"] == {"frequency": "hourly"}
    assert item["removed"] == ["frequency"]
    await save_settings(handler, TENANT, 2, {"frequency": None}, actor)
    assert (await describe_settings(TENANT))["sections"][0]["values"] == {}


async def test_clear_settings_and_budget_roll_back_together(declaration, owned_tenant):
    actor = authenticated_principal_fixture(user_id="admin", tenant_name=owned_tenant)
    scope = ScopeRef(provider="demo", scope_type="site", scope_id="one")
    target = scope.model_dump()
    service = ScopedConfigOverrideService()
    snapshot = snapshot_budget_contributions()
    register_scoped_budget_definition_validator("demo", lambda **_kwargs: None)
    register_scoped_budget_funding_resolver(
        "demo",
        lambda *, scope, document: ScopedBudgetFundingDefinition(
            (BudgetSubject(provider="demo", subject_type="site", subject_id=scope.scope_id),),
            "default",
            Decimal("100") if document else None,
        ),
    )
    try:
        await service.upsert_override(
            **target, override_document={"budget": {"monthly_budget_usd": 100}}, user_id=actor.user_id
        )
        await save_settings(sections()[declaration.name], scope, 1, {"key": "private"}, actor)
        row = await service.get_override(**target)
        with pytest.raises(ValueError, match="Edit declared sections"):
            await service.upsert_override(
                **target,
                override_document={**row.override_document, declaration.name: {}},
                expected_lock_version=2,
                user_id=actor.user_id,
            )
        with pytest.raises(ValueError, match="Cannot omit"):
            await service.upsert_override(
                **target,
                override_document={"budget": row.override_document["budget"]},
                expected_lock_version=2,
                user_id=actor.user_id,
            )
        with pytest.raises(RuntimeError, match="rollback"):
            async with tenant_write_scope(None) as session:
                assert await service.clear_override(**target, user_id=actor.user_id, session=session)
                raise RuntimeError("rollback")
        assert (await service.get_override(**target)).override_document == row.override_document
        assert (await read_settings(declaration, path=(scope,)))["key"] == "private"
        assert await service.clear_override(**target, user_id=actor.user_id)
        assert await service.get_override(**target) is None
        async with tenant_session_scope(None) as session:
            assert (
                await session.scalar(
                    sa.text("SELECT count(*) FROM connections WHERE provider_id LIKE 'extension_settings:%'")
                )
                == 0
            )
            events = (
                await session.execute(
                    sa.text(
                        "SELECT actor_user_id, before, after FROM admin_audit_events "
                        "WHERE action='extension_settings.clear'"
                    )
                )
            ).all()
            assert len(events) == 1
            assert events[0].actor_user_id == actor.user_id
            assert "private" not in str(events)
            assert (
                await session.scalar(
                    sa.text("SELECT count(*) FROM budget_change_audit WHERE resource_type='scoped_budget'")
                )
                == 2
            )
    finally:
        restore_budget_contributions(snapshot)
