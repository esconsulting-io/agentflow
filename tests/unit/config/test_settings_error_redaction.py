"""A rejected setting is never printed: a startup error names the setting and says what is wrong, not what it held.

The value can be a secret, or hold one by mistake, and startup output reaches log storage. Each route that could print
it is covered: pydantic's ``input_value``, a validator's own message, a model-level error (pydantic prints every setting
with it) and the traceback of a chained parse error.
"""

from __future__ import annotations

from collections.abc import Callable
import dataclasses
import json
import os
from pathlib import Path
import subprocess
import sys
import traceback

from alembic.config import Config
from pydantic import SecretStr, ValidationError
import pytest
from sqlalchemy.exc import ArgumentError

from agentflow_core.agent_mcp.tokens import agent_mcp_token_secret
from agentflow_core.app.middleware.auth.startup import report_auth_configuration
from agentflow_core.bootstrap.startup import Application
from agentflow_core.config.auth_issuers import M2M_ISSUERS_SETTING, USER_ISSUERS_SETTING, parse_issuer_entries
from agentflow_core.config.settings import Settings, settings
from agentflow_core.config.tenant_database import TenantDatabaseRegistrySettings
from agentflow_core.connections.providers import bundled_connection_provider
from agentflow_core.content_sources.discovery import discover_extensions
from agentflow_core.database import connection, connection_budget, tenant_registry
from agentflow_core.database.tenant_names import control_database_name
from agentflow_core.database_endpoint import DatabaseEndpoint
from agentflow_core.mcp.oauth_config import validate_mcp_oauth_configuration
from agentflow_core.migrations.schema_contract import get_database_url
from agentflow_core.observability import backend as observability
from agentflow_core.scripts.sync_system_catalog import _resolve_tenant_name
from agentflow_core.slack.tenant_config import _database_url_tenant
from agentflow_core.utils.redis_pool import build_redis_client, shared_client_limits

# Digits, so that the same value fits numeric settings.
CANARY = "7731"
WORD = f"canary{CANARY}"
ISSUER = f"https://{WORD}.example.test"


def _assert_names_only_the_setting(error: BaseException, setting: str) -> None:
    assert setting in str(error)
    assert CANARY not in "".join(traceback.format_exception(error)), setting


# --- the Settings model -----------------------------------------------------------------------------------------------


def test_no_settings_field_prints_the_value_it_rejects(monkeypatch):
    """Every field, so a new setting or validator that prints its value fails here."""
    rejected = set()
    for name in Settings.model_fields:
        with monkeypatch.context() as environment:
            environment.setenv(name, WORD)
            try:
                Settings(_env_file=None)
            except ValueError as error:
                _assert_names_only_the_setting(error, name)
                rejected.add(name)

    # One field per kind of check: a type, a literal, and validators that write their own message.
    assert {"REDIS_MAX_CONNECTIONS", "WORKER_MODE", "ENCRYPTION_KEY", "AUTH0_ALGORITHMS"} <= rejected


def test_a_model_level_error_does_not_print_the_other_settings():
    with pytest.raises(ValidationError) as error:
        Settings(_env_file=None, RUNTIME_SCOPE_PARTITIONING_ENABLED=True, SLACK_SIGNING_SECRET=WORD)

    _assert_names_only_the_setting(error.value, "RUNTIME_SCOPE_PARTITIONING_DRAIN_CONFIRMED")


def _issuers(**fields) -> str:
    return json.dumps([{"issuer": ISSUER, "audiences": ["api"], "provider": "idp", **fields}])


@pytest.mark.parametrize(
    "setting, environment",
    [
        ("ENCRYPTION_KEY", {"ENCRYPTION_KEY": WORD}),
        ("SUB_AGENT_MAX_DEPTH", {"SUB_AGENT_MAX_DEPTH": WORD}),
        ("LLM_STREAM_IDLE_TIMEOUT", {"LLM_STREAM_IDLE_TIMEOUT": WORD}),
        ("AGENTFLOW_WEB_BASE_URL", {"AGENTFLOW_WEB_BASE_URL": f"https://app.example.test:{WORD}"}),
        ("AGENTFLOW_CONNECTION_PROVIDERS[1]", {"AGENTFLOW_CONNECTION_PROVIDERS": f"notion,{WORD}!"}),
        ("CORS_ALLOWED_ORIGIN_REGEX", {"CORS_ALLOWED_ORIGIN_REGEX": f"(?P<{WORD}>a)(?P<{WORD}>b)"}),
        ("HTML_CANVAS_IMAGE_HOSTS[1]", {"HTML_CANVAS_IMAGE_HOSTS": f"cdn.example.test,{WORD}!"}),
        ("AGENTFLOW_MACHINE_AUTH_PROVIDER", {"AGENTFLOW_MACHINE_AUTH_PROVIDER": WORD, M2M_ISSUERS_SETTING: _issuers()}),
        ("AUTH_SERVICE_ISSUER", {"AUTH_SERVICE_ISSUER": ISSUER, USER_ISSUERS_SETTING: _issuers()}),
    ],
)
def test_a_process_that_refuses_to_start_prints_the_setting_and_not_its_value(setting, environment):
    auth = ("AUTH0_", "AUTH_SERVICE_", "AGENTFLOW_AUTH_")
    inherited = {name: value for name, value in os.environ.items() if not name.startswith(auth)}
    result = subprocess.run(
        [sys.executable, "-c", "import agentflow_core.config.settings"],
        cwd=Path(__file__).parents[3],
        env={**inherited, "PYTHON_DOTENV_DISABLED": "1", **environment},
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0
    # The last exception's message: a source line of the traceback can name the setting too.
    assert setting in result.stderr[result.stderr.rindex("Error: ") :]
    assert CANARY not in result.stderr


# --- trusted issuer entries -------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        _issuers(),
        _issuers(machine_when="all"),
        _issuers(machine_when={"claim": "azp", "in": ["x"], WORD: "x"}),
        _issuers(issuer=WORD),
        _issuers(issuer=f"{ISSUER}?x=1"),
        _issuers(issuer=f"http://{WORD}.example.test"),
        _issuers(provider=f"{WORD}!", machine_when="auth0_client_credentials"),
        _issuers(algorithms=[WORD], machine_when="auth0_client_credentials"),
        _issuers(jwks_url=WORD),
        _issuers(jwks_url=f"http://{WORD}.example.test/certs"),
        _issuers(jwks_url=f"{ISSUER}/certs", discovery=True),
        _issuers(**{WORD: "x"}),
        _issuers(**{WORD: None}),
    ],
)
def test_a_rejected_issuer_entry_is_identified_by_its_position(raw):
    with pytest.raises(RuntimeError) as error:
        parse_issuer_entries(
            raw,
            setting_name=M2M_ISSUERS_SETTING,
            machine=True,
            shared_issuers=frozenset({ISSUER}),
            local_development=False,
            production_like=True,
        )

    _assert_names_only_the_setting(error.value, f"{M2M_ISSUERS_SETTING}[0]")


@pytest.mark.parametrize(
    "raw, message",
    [
        (f'[{{"{WORD}": 1, "{WORD}": 2}}]', "an object repeats a key"),
        (json.dumps(json.loads(_issuers()) * 2), "entries 0 and 1"),
    ],
    ids=["keys", "issuers"],
)
def test_repeated_keys_and_issuers_are_not_printed(raw, message):
    with pytest.raises(RuntimeError, match=message) as error:
        parse_issuer_entries(
            raw, setting_name=USER_ISSUERS_SETTING, machine=False, local_development=False, production_like=False
        )

    _assert_names_only_the_setting(error.value, USER_ISSUERS_SETTING)


# --- startup readers outside the Settings model -----------------------------------------------------------------------


def _migration_url() -> str:
    return get_database_url(Config())


def _metrics_enabled() -> bool:
    return observability.signal_enabled(observability.Signal.METRICS)


def _control_database_name() -> str | None:
    return control_database_name(os.environ)


def _catalog_sync_tenant() -> str | None:
    return _resolve_tenant_name(os.environ["DATABASE_URL"])


def _redis_client() -> object:
    return build_redis_client(os.environ["REDIS_URL"], shared_client_limits())


@pytest.mark.parametrize(
    "setting, value, read",
    [
        # An unescaped "@" in a password moves the rest of it to where the port, host, database or query is parsed.
        ("DATABASE_URL", f"postgresql://app:p@ss:{WORD}@db/main", DatabaseEndpoint.from_env),
        ("DATABASE_URL", f"postgresql://app:p@ss:{WORD}@db/main", connection._build_healthcheck_database_url),
        ("DATABASE_URL", f"postgresql://app:p@ss:{WORD}@db/main", _migration_url),
        ("DATABASE_URL", f"postgresql://app:p@{WORD}@db/main", DatabaseEndpoint.from_env),
        ("DATABASE_URL", f"postgresql://app:p@ss/{WORD}@db/main", DatabaseEndpoint.from_env),
        ("DATABASE_URL", f"postgresql://app:p@{WORD}?x@db/main", DatabaseEndpoint.from_env),
        ("DATABASE_URL", f"postgresql://app:p@[{WORD}]x@db/main", DatabaseEndpoint.from_env),
        ("DATABASE_URL", WORD, DatabaseEndpoint.from_env),
        ("DATABASE_URL", f"{WORD}://db/main", connection._parse_healthcheck_database_config),
        ("DATABASE_URL", f"{WORD}://db/main", _migration_url),
        ("AGENTFLOW_CONTROL_DATABASE_URL", f"postgresql://app:{WORD}\u2100@db/main", _control_database_name),
        ("PREWARM_TENANTS", f"acme,{WORD}!", Application._startup_tenant_names),
        ("TENANT", f"{WORD}!", Application._startup_tenant_names),
        ("REDIS_URL", f"redis://:{WORD}/x@cache:6379/0", _redis_client),
        ("AURORA_ENDPOINT", f"app:{WORD}@db", DatabaseEndpoint.from_env),
        ("AURORA_ENDPOINT", f"db:{WORD}/main", connection._parse_healthcheck_database_config),
        ("AURORA_PORT", WORD, DatabaseEndpoint.from_env),
        ("AURORA_PORT", WORD, connection._build_healthcheck_database_url),
        ("DB_POOL_SIZE", WORD, connection_budget.configured_connection_footprint),
        ("DB_TENANT_IDLE_TTL_SECONDS", WORD, TenantDatabaseRegistrySettings.from_env),
        ("DB_TENANT_IDLE_TTL_SECONDS", f"-{CANARY}", TenantDatabaseRegistrySettings.from_env),
        ("AGENTFLOW_OBSERVABILITY_BACKEND", WORD, observability._build),
        ("AGENTFLOW_METRICS_ENABLED", WORD, _metrics_enabled),
    ],
)
def test_a_rejected_environment_variable_is_not_printed(monkeypatch, setting, value, read: Callable[[], object]):
    if setting.startswith("AURORA_"):
        monkeypatch.delenv("DATABASE_URL", raising=False)
        for name in ("AURORA_ENDPOINT", "AURORA_USERNAME", "AURORA_PASSWORD"):
            monkeypatch.setenv(name, "aurora")
    elif setting == "DATABASE_URL":
        monkeypatch.delenv("AURORA_ENDPOINT", raising=False)
    elif setting == "TENANT":
        monkeypatch.delenv("PREWARM_TENANTS", raising=False)
    monkeypatch.setenv(setting, value)

    with pytest.raises((ValueError, RuntimeError, ArgumentError)) as error:
        read()

    _assert_names_only_the_setting(error.value, setting)


@pytest.mark.parametrize(
    "setting, value, read",
    [
        ("AGENTFLOW_AUTH_DEFAULT_TENANT", f" {WORD}", report_auth_configuration),
        ("AGENT_MCP_TOKEN_SECRET", SecretStr(f"{WORD}\udc80"), agent_mcp_token_secret),
    ],
)
def test_a_settings_value_rejected_after_import_is_not_printed(monkeypatch, setting, value, read):
    monkeypatch.setattr(settings, setting, value)

    with pytest.raises(RuntimeError) as error:
        read()

    _assert_names_only_the_setting(error.value, setting)


@pytest.mark.parametrize(
    "setting, value",
    [
        ("MCP_OAUTH_PUBLIC_CALLBACK_URL", f"https://[{WORD}]/callback"),
        ("AGENT_MCP_PUBLIC_BASE_URL", f"https://[{WORD}]"),
        ("MCP_OAUTH_COMPLETION_ORIGINS", f"https://[{WORD}]"),
        ("MCP_OAUTH_PUBLIC_CALLBACK_URL", f"https://api.example.test:{WORD}/callback"),
        ("AGENT_MCP_PUBLIC_BASE_URL", f"https://api.example.test:{WORD}"),
        ("MCP_OAUTH_COMPLETION_ORIGINS", f"https://app.example.test:{WORD}"),
        ("MCP_OAUTH_ALLOWED_REDIRECT_ORIGINS", f"https://{WORD}.example.test"),
    ],
)
def test_a_rejected_mcp_oauth_url_is_not_printed(monkeypatch, setting, value):
    urls = {
        "MCP_OAUTH_PUBLIC_CALLBACK_URL": ""
        if setting == "AGENT_MCP_PUBLIC_BASE_URL"
        else "https://api.example.test/cb",
        "MCP_OAUTH_ALLOWED_REDIRECT_ORIGINS": "",
        "MCP_OAUTH_COMPLETION_ORIGINS": "https://app.example.test",
        setting: value,
    }
    monkeypatch.setattr(settings, "LOCAL_DEVELOPMENT", False)
    for name, url in urls.items():
        monkeypatch.setattr(settings, name, url)

    with pytest.raises(ValueError) as error:
        validate_mcp_oauth_configuration()

    _assert_names_only_the_setting(error.value, setting)


@pytest.mark.parametrize(
    "url, host",
    [
        ("postgresql://app:secret@@socket/main", "@socket"),
        ("postgresql://app@corp:secret@db/main?application_name=a@b", "db"),
    ],
    ids=["abstract-socket", "username-and-query-value"],
)
def test_an_at_sign_outside_the_password_is_still_accepted(url, host):
    assert DatabaseEndpoint.from_env({"DATABASE_URL": url}).url.host == host


@pytest.mark.parametrize("read", [_database_url_tenant, _catalog_sync_tenant], ids=["slack", "catalog-sync"])
def test_the_tenant_is_read_from_a_database_url_that_urlparse_refuses(monkeypatch, read):
    """``urlparse`` rejects this password, which the driver accepts, with an error that prints it."""
    monkeypatch.delenv("TENANT", raising=False)
    monkeypatch.setenv("DATABASE_URL", f"postgresql://app:{WORD}\u2100@db/main")

    assert read() == "main"


def _check_connection_ceiling() -> None:
    footprint = dataclasses.replace(connection_budget.configured_connection_footprint(), total=10_000)
    connection_budget.check_connection_ceiling(footprint, int(CANARY))


@pytest.mark.parametrize(
    "setting, read",
    [
        ("DB_TENANT_ADMISSION_LIMIT", lambda: tenant_registry._assert_admission_limit_fits_pool_capacity(int(CANARY))),
        ("DB_MAX_CONNECTIONS_PER_PROCESS", _check_connection_ceiling),
        ("AGENTFLOW_CONNECTION_PROVIDERS", lambda: bundled_connection_provider(WORD)),
        ("AGENTFLOW_EXTENSION_MODULES", lambda: discover_extensions([f"{WORD}!"])),
    ],
)
def test_a_rejected_startup_value_is_not_printed(setting, read: Callable[[], object]):
    with pytest.raises((ValueError, RuntimeError)) as error:
        read()

    _assert_names_only_the_setting(error.value, setting)
