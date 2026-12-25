"""Tenant setup operations supplied by the runtime to the database provisioner."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import importlib


@dataclass(frozen=True, slots=True)
class TenantSetup:
    model_defaults: Callable[[], tuple[tuple[str, ...], str | None]]
    seed: Callable[[str], Awaitable[None]]
    provision_s3_bucket: Callable[[str], Awaitable[tuple[str, bool]]]
    deprovision_s3_bucket: Callable[[str], Awaitable[tuple[str, bool]]]


def _load_tenant_setup() -> TenantSetup:
    # Only tenant setup should load the system catalog and its extension providers.
    return importlib.import_module("agentflow_core.bootstrap.provisioning").setup


tenant_setup: Callable[[], TenantSetup] = _load_tenant_setup
