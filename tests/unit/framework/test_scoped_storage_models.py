from __future__ import annotations

from importlib import import_module

import pytest
from sqlalchemy import CheckConstraint, UniqueConstraint

from framework.database.migration_models import (
    ScopedConfigOverrideModel,
    ScopedResourceBindingModel,
    TenantMappingModel,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _unique_constraint_names(model: type) -> set[str]:
    return {
        constraint.name
        for constraint in model.__table__.constraints
        if isinstance(constraint, UniqueConstraint) and constraint.name is not None
    }


def _check_constraint_names(model: type) -> set[str]:
    return {
        constraint.name
        for constraint in model.__table__.constraints
        if isinstance(constraint, CheckConstraint) and constraint.name is not None
    }


def test_scoped_storage_migration_extends_current_head() -> None:
    migration = import_module("migrations.versions.0106_scoped_storage_primitives")

    assert migration.revision == "0106_scoped_storage_primitives"
    assert migration.down_revision == "0105_repair_goal_foundation_schema"


def test_tenant_mapping_model_defines_external_scope_uniqueness() -> None:
    assert TenantMappingModel.__tablename__ == "tenant_mappings"
    assert "uq_tenant_mappings_provider_external_scope" in _unique_constraint_names(TenantMappingModel)


def test_scoped_config_override_model_defines_scope_uniqueness_and_json_object_check() -> None:
    assert ScopedConfigOverrideModel.__tablename__ == "scoped_config_overrides"
    assert "uq_scoped_config_overrides_provider_scope" in _unique_constraint_names(ScopedConfigOverrideModel)
    assert "check_scoped_config_overrides_document_object" in _check_constraint_names(ScopedConfigOverrideModel)


def test_scoped_resource_binding_model_defines_resource_uniqueness_and_json_array_checks() -> None:
    assert ScopedResourceBindingModel.__tablename__ == "scoped_resource_bindings"
    assert "uq_scoped_resource_bindings_provider_scope_resource" in _unique_constraint_names(ScopedResourceBindingModel)
    checks = _check_constraint_names(ScopedResourceBindingModel)
    assert "check_scoped_resource_bindings_action" in checks
    assert "check_scoped_resource_bindings_document_object" in checks
    assert "check_scoped_resource_bindings_included_array" in checks
    assert "check_scoped_resource_bindings_excluded_array" in checks
