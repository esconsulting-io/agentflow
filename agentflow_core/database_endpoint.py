"""One PostgreSQL endpoint for tenant runtime, migrations and provisioning."""

from collections.abc import Mapping
from dataclasses import dataclass
import re

from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError

from agentflow_core.config import environment as envvars

TENANT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")


def validate_tenant_name(name: str) -> str:
    name = name.strip().lower()
    if not name:
        raise ValueError("Tenant name cannot be empty")
    if not TENANT_NAME_RE.fullmatch(name):
        raise ValueError("Invalid tenant name: must be 1-63 lowercase alphanumeric, hyphen, or underscore characters")
    return name


def _password_ended_early(value: str, url: URL) -> bool:
    """Whether an unescaped ``@`` in the password left the rest of it in the host, database or query."""
    if url.password is None:
        return False
    location, _, query = value.partition("://")[2].partition(":")[2].partition("@")[2].partition("?")
    # A leading "@" is libpq's abstract socket form, and a query value may hold an "@".
    return "@" in location[1:] or any("@" in option.partition("=")[0] for option in query.split("&"))


def make_database_url(value: str) -> URL:
    """``make_url`` for ``DATABASE_URL``, without repeating part of the URL when it is malformed.

    ``make_url`` ends the password at the first ``@``. It reads the rest as the port, whose error prints it, or as the
    host, which the driver prints when it cannot connect.
    """
    try:
        url = make_url(value)
    except ArgumentError:
        raise ArgumentError("DATABASE_URL must look like postgresql://user:password@host:5432/database") from None
    except ValueError:
        url = None
    if url is None or _password_ended_early(value, url):
        raise ValueError(
            "DATABASE_URL has an invalid host, port or database; percent-encode any special characters in its user "
            "name and password"
        )
    return url


def parse_host(name: str, value: str) -> str:
    """Refuse a URL or credentials in a host setting, which a URL parser or the driver would print."""
    if not value.startswith("/") and any(character in value[1:] for character in "/?@"):
        raise ValueError(f"{name} must be only a host name, without a scheme, credentials or path")
    return value


def parse_port(name: str, value: str) -> int:
    try:
        return int(value)
    except ValueError:
        raise ValueError(f"{name} must be an integer") from None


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
                host=parse_host("AURORA_ENDPOINT", host),
                port=parse_port("AURORA_PORT", values.get("AURORA_PORT", "5432")),
            )
        elif values.get("DATABASE_URL"):
            url = make_database_url(values["DATABASE_URL"])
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
                host=parse_host("POSTGRES_HOST", host),
                port=parse_port("POSTGRES_PORT", values.get("POSTGRES_PORT", "5432")),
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
        if "POSTGRES_PORT" in values and parse_port("POSTGRES_PORT", values["POSTGRES_PORT"]) != (url.port or 5432):
            raise ValueError("POSTGRES_PORT conflicts with the runtime database endpoint")
        return cls(url)
