"""Validated installation settings for tenant database admission and lifecycle."""

from __future__ import annotations

import os

from pydantic import BaseModel, ConfigDict, Field

from agentflow_core.config.database_pool import DB_MAX_OVERFLOW_DEFAULT, DB_POOL_SIZE_DEFAULT, parse_env_int
from agentflow_core.config.env_types import env_bool


def pool_capacity() -> int:
    return parse_env_int("DB_POOL_SIZE", DB_POOL_SIZE_DEFAULT, minimum=1) + parse_env_int(
        "DB_MAX_OVERFLOW", DB_MAX_OVERFLOW_DEFAULT, minimum=0
    )


def _float_env(name: str, default: float) -> float:
    raw = os.getenv(name)
    try:
        return default if raw is None else float(raw)
    except ValueError:
        raise ValueError(f"{name} must be a number") from None


class TenantDatabaseRegistrySettings(BaseModel):
    """Frozen, finite operational bounds; explicit construction does not read the environment."""

    model_config = ConfigDict(
        frozen=True,
        strict=True,
        extra="forbid",
        allow_inf_nan=False,
        populate_by_name=True,
        hide_input_in_errors=True,
    )

    enabled: bool = Field(default=True, alias="DB_TENANT_REGISTRY_ENABLED")
    max_instances: int = Field(default=200, ge=1, alias="MAX_TENANT_DATABASE_INSTANCES")
    tenant_admission_limit: int = Field(
        default=DB_POOL_SIZE_DEFAULT + DB_MAX_OVERFLOW_DEFAULT, ge=1, alias="DB_TENANT_ADMISSION_LIMIT"
    )
    process_admission_limit: int = Field(default=50, ge=1, alias="DB_PROCESS_ADMISSION_LIMIT")
    admission_timeout_seconds: float = Field(default=1.0, ge=0.001, alias="DB_ADMISSION_TIMEOUT_SECONDS")
    retry_after_seconds: int = Field(default=1, ge=1, alias="DB_BUSY_RETRY_AFTER_SECONDS")
    idle_eviction_enabled: bool = Field(default=True, alias="DB_TENANT_IDLE_EVICTION_ENABLED")
    idle_ttl_seconds: float = Field(default=900.0, ge=0.001, alias="DB_TENANT_IDLE_TTL_SECONDS")
    sweep_interval_seconds: float = Field(default=60.0, ge=0.001, alias="DB_TENANT_SWEEP_INTERVAL_SECONDS")
    shutdown_timeout_seconds: float = Field(default=20.0, ge=0, alias="DB_REGISTRY_SHUTDOWN_TIMEOUT_SECONDS")

    @classmethod
    def from_env(cls) -> TenantDatabaseRegistrySettings:
        process_limit = parse_env_int("DB_PROCESS_ADMISSION_LIMIT", 50, minimum=1)
        return cls(
            DB_TENANT_REGISTRY_ENABLED=env_bool("DB_TENANT_REGISTRY_ENABLED", default=True),
            MAX_TENANT_DATABASE_INSTANCES=parse_env_int("MAX_TENANT_DATABASE_INSTANCES", 200, minimum=1),
            DB_TENANT_ADMISSION_LIMIT=parse_env_int(
                "DB_TENANT_ADMISSION_LIMIT", min(pool_capacity(), process_limit), minimum=1
            ),
            DB_PROCESS_ADMISSION_LIMIT=process_limit,
            DB_ADMISSION_TIMEOUT_SECONDS=_float_env("DB_ADMISSION_TIMEOUT_SECONDS", 1.0),
            DB_BUSY_RETRY_AFTER_SECONDS=parse_env_int("DB_BUSY_RETRY_AFTER_SECONDS", 1, minimum=1),
            DB_TENANT_IDLE_EVICTION_ENABLED=env_bool("DB_TENANT_IDLE_EVICTION_ENABLED", default=True),
            DB_TENANT_IDLE_TTL_SECONDS=_float_env("DB_TENANT_IDLE_TTL_SECONDS", 900.0),
            DB_TENANT_SWEEP_INTERVAL_SECONDS=_float_env("DB_TENANT_SWEEP_INTERVAL_SECONDS", 60.0),
            DB_REGISTRY_SHUTDOWN_TIMEOUT_SECONDS=_float_env("DB_REGISTRY_SHUTDOWN_TIMEOUT_SECONDS", 20.0),
        )
