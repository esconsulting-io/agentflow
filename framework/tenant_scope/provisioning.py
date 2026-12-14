"""Tenant setup operations supplied by the runtime to the database provisioner."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class TenantSetup:
    model_defaults: Callable[[], tuple[tuple[str, ...], str | None]]
    seed: Callable[[str], Awaitable[None]]
    provision_s3_bucket: Callable[[str], Awaitable[tuple[str, bool]]]
    deprovision_s3_bucket: Callable[[str], Awaitable[tuple[str, bool]]]


# The framework package binds this before loading the database, including for the standalone CLI.
# This contract must stay independent of all other framework modules during package initialization.
tenant_setup: Callable[[], TenantSetup]
