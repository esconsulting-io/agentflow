"""One PostgreSQL endpoint for tenant runtime, migrations and provisioning."""

from collections.abc import Mapping
from dataclasses import dataclass
import re

from sqlalchemy.engine import URL, make_url

from config import environment as envvars

TENANT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")


def validate_tenant_name(name: str) -> str:
    name = name.strip().lower()
    if not name:
        raise ValueError("Tenant name cannot be empty")
    if not TENANT_NAME_RE.fullmatch(name):
        raise ValueError("Invalid tenant name: must be 1-63 lowercase alphanumeric, hyphen, or underscore characters")
    return name


@dataclass(frozen=True, slots=True)
class DatabaseEndpoint:
    url: URL

    def url_for(self, database: str, *, drivername: str = "postgresql+asyncpg") -> URL:
        return self.url.set(database=validate_tenant_name(database), drivername=drivername)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "DatabaseEndpoint":
        values = envvars.process_environment() if env is None else env
        host = values.get("AURORA_ENDPOINT")
        username = values.get("AURORA_USERNAME")
        password = values.get("AURORA_PASSWORD")
        if host and username and password is not None:
            url = URL.create(
                "postgresql+asyncpg",
                username=username,
                password=password,
                host=host,
                port=int(values.get("AURORA_PORT", "5432")),
            )
        elif values.get("DATABASE_URL"):
            url = make_url(values["DATABASE_URL"])
            if url.drivername not in {"postgres", "postgresql", "postgresql+asyncpg"}:
                raise ValueError("Unsupported PostgreSQL DATABASE_URL scheme")
            url = url.set(drivername="postgresql+asyncpg")
        else:
            host = values.get("POSTGRES_HOST")
            username = values.get("POSTGRES_USER")
            password = values.get("POSTGRES_PASSWORD")
            if not host or not username or password is None:
                raise RuntimeError("DATABASE_URL or complete AURORA_* or POSTGRES_* database configuration is required")
            url = URL.create(
                "postgresql+asyncpg",
                username=username,
                password=password,
                host=host,
                port=int(values.get("POSTGRES_PORT", "5432")),
            )
        # Legacy provisioning overrides must never point DDL at a different endpoint
        # from tenant bootstrap. Fail before connecting, without exposing credentials.
        for key, expected in (
            ("POSTGRES_HOST", url.host),
            ("POSTGRES_USER", url.username),
            ("POSTGRES_PASSWORD", url.password),
        ):
            if key in values and values[key] != expected:
                raise ValueError(f"{key} conflicts with the runtime database endpoint")
        if "POSTGRES_PORT" in values and int(values["POSTGRES_PORT"]) != (url.port or 5432):
            raise ValueError("POSTGRES_PORT conflicts with the runtime database endpoint")
        return cls(url)
