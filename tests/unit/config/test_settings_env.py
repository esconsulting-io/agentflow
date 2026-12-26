from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

import pytest

_SLEEP_TIME_SETTINGS = (
    "AGENTFLOW_SLEEP_TIME_ENABLED",
    "AGENTFLOW_SLEEP_TIME_RECOVERY_ENABLED",
)


@pytest.mark.parametrize("value", ["true", "false"])
def test_retired_chat_budget_enforcement_variable_is_ignored(value):
    """Deploy configuration may still set the retired switch; it neither fails startup nor disables budgets."""
    name = "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED"
    result = subprocess.run(
        [sys.executable, "-c", f"from agentflow_core.config import settings; print(hasattr(settings, {name!r}))"],
        cwd=Path(__file__).parents[3],
        env={**os.environ, name: value},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "False"


@pytest.mark.parametrize(
    "value, expected",
    [(None, "None"), ("", "None"), ("0", "None"), ("15", "15.0"), ("-1", None), ("nan", None), ("soon", None)],
)
def test_usage_metrics_deadline_is_opt_in(value, expected):
    environment = os.environ.copy()
    name = "USAGE_METRICS_DEADLINE_SECONDS"
    environment.pop(name, None)
    if value is not None:
        environment[name] = value
    result = subprocess.run(
        [sys.executable, "-c", f"from agentflow_core.config import settings; print(settings.{name})"],
        cwd=Path(__file__).parents[3],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    if expected is None:
        assert result.returncode != 0
        assert "ValueError" in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip().splitlines()[-1] == expected


@pytest.mark.parametrize(
    "value, expected",
    [(None, "False"), ("", "False"), ("false", "False"), ("0", "False"), ("true", "True"), (" On ", "True")],
)
def test_usage_metrics_shared_gate_is_opt_in(value, expected):
    environment = os.environ.copy()
    name = "USAGE_METRICS_SHARED_GATE"
    environment.pop(name, None)
    if value is not None:
        environment[name] = value
    result = subprocess.run(
        [sys.executable, "-c", f"from agentflow_core.config import settings; print(settings.{name})"],
        cwd=Path(__file__).parents[3],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == expected


def _read_sleep_time_settings(**overrides: str) -> subprocess.CompletedProcess[str]:
    environment = os.environ.copy()
    for setting_name in _SLEEP_TIME_SETTINGS:
        environment.pop(setting_name, None)
    environment.update(overrides)
    return subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "from agentflow_core.config import settings; "
                "print(settings.AGENTFLOW_SLEEP_TIME_ENABLED, "
                "settings.AGENTFLOW_SLEEP_TIME_RECOVERY_ENABLED)"
            ),
        ],
        cwd=Path(__file__).parents[3],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )


def test_sleep_time_maintenance_defaults_to_disabled():
    result = _read_sleep_time_settings()

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "False False"


@pytest.mark.parametrize(("value", "expected"), [("true", True), ("TRUE", True), ("1", True), ("off", False)])
@pytest.mark.parametrize("setting_name", _SLEEP_TIME_SETTINGS)
def test_sleep_time_maintenance_uses_the_shared_boolean_dialect(monkeypatch, setting_name, value, expected):
    from agentflow_core.config import settings as config_settings

    monkeypatch.setenv(setting_name, value)
    assert config_settings._env_bool(setting_name, default=False) is expected


@pytest.mark.parametrize("setting_name", _SLEEP_TIME_SETTINGS)
def test_sleep_time_maintenance_rejects_ambiguous_values(monkeypatch, setting_name):
    from agentflow_core.config import settings as config_settings

    monkeypatch.setenv(setting_name, "enabled")
    with pytest.raises(ValueError, match=f"{setting_name} must be a boolean value"):
        config_settings._env_bool(setting_name, default=False)


def test_env_bool_uses_default_for_unset_or_blank_values(monkeypatch):
    from agentflow_core.config import settings as config_settings

    monkeypatch.delenv("AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED", raising=False)
    assert config_settings._env_bool("AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED", default=True) is True

    monkeypatch.setenv("AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED", "")
    assert config_settings._env_bool("AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED", default=False) is False


def test_env_bool_rejects_ambiguous_values(monkeypatch):
    from agentflow_core.config import settings as config_settings

    monkeypatch.setenv("AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED", "maybe")
    with pytest.raises(ValueError, match="AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED"):
        config_settings._env_bool("AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED", default=True)


def test_runtime_scope_partitioning_activation_requires_confirmed_drain(monkeypatch):
    from agentflow_core.config import settings as config_settings

    monkeypatch.setenv("RUNTIME_SCOPE_PARTITIONING_ENABLED", "true")
    monkeypatch.setenv("RUNTIME_SCOPE_PARTITIONING_DRAIN_CONFIRMED", "false")
    with pytest.raises(ValueError, match="requires.*DRAIN_CONFIRMED=true"):
        config_settings._runtime_scope_partitioning_activation()

    monkeypatch.setenv("RUNTIME_SCOPE_PARTITIONING_DRAIN_CONFIRMED", "true")
    assert config_settings._runtime_scope_partitioning_activation() is True


def test_bounded_positive_int_env_rejects_cleanup_limits_above_hard_cap(monkeypatch):
    from agentflow_core.config import settings as config_settings

    monkeypatch.setenv("RUNTIME_SCOPE_POLICY_SNAPSHOT_CLEANUP_BATCH_SIZE", "5001")
    with pytest.raises(ValueError, match="at most 5000"):
        config_settings._bounded_positive_int_env(
            "RUNTIME_SCOPE_POLICY_SNAPSHOT_CLEANUP_BATCH_SIZE", "1000", maximum=5000
        )


@pytest.mark.parametrize("invalid_value", ["nan", "inf", "-1"])
def test_llm_budget_caps_reject_non_finite_and_non_positive_values(monkeypatch, invalid_value):
    """``float()`` happily returns inf/nan, and either one silently disables enforcement."""
    from agentflow_core.config import settings as config_settings

    setting_name = "LLM_BUDGET_PER_TENANT"
    monkeypatch.setenv(setting_name, invalid_value)
    with pytest.raises(ValueError, match=f"{setting_name} must be a finite float greater than 0"):
        config_settings._positive_finite_float_env(setting_name, "100.0")


@pytest.mark.parametrize("setting_name", ["LLM_BUDGET_PER_TENANT", "LLM_BUDGET_PER_USER"])
def test_llm_budget_cap_of_infinity_fails_startup(setting_name):
    """The rejection must land at import, not at the first budget preflight of the day."""
    result = subprocess.run(
        [sys.executable, "-c", "import agentflow_core.config.settings"],
        cwd=Path(__file__).parents[3],
        env={**os.environ, setting_name: "inf"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert f"{setting_name} must be a finite float greater than 0" in result.stderr


@pytest.mark.parametrize(
    ("setting_name", "invalid_value"),
    [
        ("AGENTFLOW_FILE_TOOL_MAX_KB_DOCUMENT_BYTES", str(257 * 1024 * 1024)),
    ],
)
def test_kb_source_limits_reject_unsafe_configuration(monkeypatch, setting_name, invalid_value):
    from agentflow_core.config.settings import Settings

    monkeypatch.setenv(setting_name, invalid_value)
    with pytest.raises(ValueError, match=setting_name):
        Settings()


@pytest.mark.parametrize(
    "value, expected",
    [
        (None, "None"),
        ("https://app.example.test", "https://app.example.test"),
        ("https://{tenant}.app.example.test", "https://{tenant}.app.example.test"),
        ("https://prefix-{tenant}.example.test", None),
        ("https://{tenant}.{tenant}.example.test", None),
        ("https://{other}.example.test", None),
        ("https://app.example.test/path", None),
        ("ftp://app.example.test", None),
    ],
)
def test_web_base_url_allows_one_tenant_hostname_label(value, expected):
    """One complete {tenant} hostname label is allowed; any other placeholder shape fails at import."""
    environment = os.environ.copy()
    name = "AGENTFLOW_WEB_BASE_URL"
    environment.pop(name, None)
    if value is not None:
        environment[name] = value
    result = subprocess.run(
        [sys.executable, "-c", "from agentflow_core.config import settings; print(settings.WEB_BASE_URL)"],
        cwd=Path(__file__).parents[3],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    if expected is None:
        assert result.returncode != 0
        assert "ValueError" in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == expected


@pytest.mark.parametrize("value, expected", [(None, "600"), ("900", "900"), ("0", None)])
def test_evaluation_chat_timeout_defaults_to_ten_minutes_and_is_configurable(value, expected):
    environment = os.environ.copy()
    name = "AGENTFLOW_EVALUATION_CHAT_TIMEOUT_SECONDS"
    environment.pop(name, None)
    if value is not None:
        environment[name] = value
    result = subprocess.run(
        [sys.executable, "-c", f"from agentflow_core.config import settings; print(settings.{name})"],
        cwd=Path(__file__).parents[3],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    if expected is None:
        assert result.returncode != 0
        assert f"{name} must be a positive integer" in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip().splitlines()[-1] == expected


def _import_with_env(code: str, **values: str | None) -> subprocess.CompletedProcess[str]:
    environment = os.environ.copy()
    environment["PYTHON_DOTENV_DISABLED"] = "1"
    for name, value in values.items():
        environment.pop(name, None)
        if value is not None:
            environment[name] = value
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=Path(__file__).parents[3],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    "value, expected",
    [
        (None, "contoso=True fabrikam=True"),
        ("contoso", "contoso=True fabrikam=False"),
        ("contoso,fabrikam", "contoso=True fabrikam=True"),
        ("", None),
        ("contoso, fabrikam", None),
        ("contoso,,fabrikam", None),
        ("contoso,contoso", None),
    ],
)
def test_goals_are_on_for_every_tenant_unless_an_allowlist_restricts_them(value, expected):
    result = _import_with_env(
        "from agentflow_core.goals.feature_policy import is_goal_feature_enabled as on; "
        'print(f\'contoso={on("contoso")} fabrikam={on("fabrikam")}\')',
        GOAL_FEATURE_TENANT_ALLOWLIST=value,
    )
    if expected is None:
        assert result.returncode != 0
        assert "GOAL_FEATURE_TENANT_ALLOWLIST" in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip().splitlines()[-1] == expected


@pytest.mark.parametrize(
    "value, expected",
    [
        (None, "[]"),
        ("", "[]"),
        ("contoso,fabrikam-2", "['contoso', 'fabrikam-2']"),
        ("contoso, fabrikam", None),
        ("contoso,,fabrikam", None),
        ("Contoso", None),
        ("contoso,contoso", None),
    ],
)
def test_chat_only_member_tenants_accept_only_exact_names(value, expected):
    """Fails if a misspelled name starts the process and silently leaves its tenant unrestricted."""
    result = _import_with_env(
        "from agentflow_core.config.settings import settings; "
        "print(sorted(settings.AGENTFLOW_CHAT_ONLY_MEMBER_TENANTS))",
        AGENTFLOW_CHAT_ONLY_MEMBER_TENANTS=value,
    )
    if expected is None:
        assert result.returncode != 0
        assert "AGENTFLOW_CHAT_ONLY_MEMBER_TENANTS" in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip().splitlines()[-1] == expected


_LEGACY_CLAIM_PROBE = (
    "from agentflow_core.app.middleware.auth.claims import parse_special_keys; "
    "print(parse_special_keys({"
    "'https://legacy.example.com/tenant': 'contoso', 'legacy': {'role': 'admin'}"
    '})["agentflow"])'
)


def test_legacy_auth0_claims_are_not_accepted_by_default():
    result = _import_with_env(_LEGACY_CLAIM_PROBE, AUTH0_LEGACY_CLAIM_KEY=None, AUTH0_LEGACY_CLAIM_NAMESPACES=None)

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "{}"


def test_configured_legacy_auth0_claims_are_accepted():
    result = _import_with_env(
        _LEGACY_CLAIM_PROBE,
        AUTH0_LEGACY_CLAIM_KEY="legacy",
        AUTH0_LEGACY_CLAIM_NAMESPACES="https://legacy.example.com/",
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "{'role': 'admin', 'tenant': 'contoso'}"


@pytest.mark.parametrize(
    "name, value",
    [
        ("AUTH0_LEGACY_CLAIM_KEY", ""),
        ("AUTH0_LEGACY_CLAIM_KEY", " legacy"),
        ("AUTH0_LEGACY_CLAIM_NAMESPACES", ""),
        ("AUTH0_LEGACY_CLAIM_NAMESPACES", "https://legacy.example.com"),
        ("AUTH0_LEGACY_CLAIM_NAMESPACES", "legacy.example.com/"),
        ("AUTH0_LEGACY_CLAIM_NAMESPACES", "https://a.example.com/, https://b.example.com/"),
        ("AUTH0_LEGACY_CLAIM_NAMESPACES", "https://a.example.com/,https://a.example.com/"),
    ],
)
def test_malformed_legacy_auth0_claim_settings_fail_startup(name, value):
    result = _import_with_env("import agentflow_core.config.settings", **{name: value})

    assert result.returncode != 0
    assert name in result.stderr


@pytest.mark.parametrize("environment", ["development", "dev-next", "test"])
def test_invalid_settings_fail_startup_in_nonproduction(environment):
    result = _import_with_env(
        "import agentflow_core.config.settings", ENVIRONMENT=environment, LOCAL_DEVELOPMENT="invalid-bool"
    )
    assert result.returncode != 0
    assert "LOCAL_DEVELOPMENT" in result.stderr


@pytest.mark.parametrize("environment", ["development", "dev", "test", "dev-next"])
def test_environment_name_alone_does_not_enable_local_security_fallbacks(environment):
    result = _import_with_env(
        "from agentflow_core.config.settings import local_development_features_enabled; "
        "print(local_development_features_enabled())",
        ENVIRONMENT=environment,
        LOCAL_DEVELOPMENT="false",
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "False"


def test_zero_worker_concurrency_refuses_startup_instead_of_stranding_all_tenant_polls():
    """Every worker semaphore would otherwise have zero permits and polling would never start."""
    result = _import_with_env("import agentflow_core.app.lifespan", WORKER_CONCURRENCY="0")
    assert result.returncode == 1
    assert "WORKER_CONCURRENCY" in result.stderr
    assert "greater_than" in result.stderr


@pytest.mark.parametrize(
    "name,value,expected",
    [
        ("SUB_AGENT_MAX_DEPTH", "0", None),
        ("SUB_AGENT_MAX_DEPTH", "bad", None),
        ("SUB_AGENT_MAX_DEPTH", "7", "7"),
        ("AGENTFLOW_MAX_CONCURRENT_TOOLS", "3", None),
    ],
)
def test_tool_admission_configuration_is_explicit_at_startup(name, value, expected):
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from agentflow_core.config.settings import SUB_AGENT_MAX_DEPTH; print(SUB_AGENT_MAX_DEPTH)",
        ],
        cwd=Path(__file__).parents[3],
        env={**os.environ, name: value},
        capture_output=True,
        text=True,
        check=False,
    )
    if expected is None:
        assert result.returncode != 0
        assert "ValueError" in result.stderr
        if name == "AGENTFLOW_MAX_CONCURRENT_TOOLS":
            assert "configure TOOL_ROOT_CONCURRENCY_LIMIT" in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip().splitlines()[-1] == expected


@pytest.mark.parametrize("value,error", [("0", "greater_than"), ("nan", "finite_number")])
@pytest.mark.parametrize("name", ["APPROVAL_REDIS_POLL_INTERVAL_SECONDS", "QUESTION_REDIS_POLL_INTERVAL_SECONDS"])
def test_poll_interval_refuses_startup_before_unbounded_or_invalid_polling(value, error, name):
    result = _import_with_env("import agentflow_core.config.settings", **{name: value})
    assert result.returncode == 1
    assert name in result.stderr
    assert error in result.stderr


def test_approval_poller_uses_validated_installation_interval_override():
    result = _import_with_env(
        "from agentflow_core.approvals import approval_redis_coordination; "
        "print(approval_redis_coordination.settings.APPROVAL_REDIS_POLL_INTERVAL_SECONDS)",
        APPROVAL_REDIS_POLL_INTERVAL_SECONDS="0.125",
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "0.125"


@pytest.mark.parametrize(
    "settings, error",
    [
        ({"LLM_STREAM_IDLE_TIMEOUT": "inf"}, "LLM_STREAM_IDLE_TIMEOUT"),
        ({"LLM_STREAM_RETRY_MAX_TOTAL": "nan"}, "LLM_STREAM_RETRY_MAX_TOTAL"),
        ({"LLM_STREAM_RETRY_BASE_DELAY": "8", "LLM_STREAM_RETRY_MAX_DELAY": "1"}, "LLM_STREAM_RETRY_BASE_DELAY"),
    ],
)
def test_invalid_provider_deadlines_and_backoff_refuse_startup(settings, error):
    result = _import_with_env("import agentflow_core.config.settings", **settings)
    assert result.returncode != 0
    assert error in result.stderr


def test_fractional_first_chunk_timeout_preserves_positive_transport_timeout():
    result = _import_with_env(
        "from agentflow_core.config.settings import LITELLM_TIMEOUT; print(LITELLM_TIMEOUT)",
        LLM_STREAM_FIRST_CHUNK_TIMEOUT="0.2",
        LITELLM_TIMEOUT=None,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "1"


@pytest.mark.parametrize("name", ["MCP_TOKEN_REFRESH_WORKER_ENABLED", "MCP_TOOL_PROJECTION_REFRESH_WORKER_ENABLED"])
@pytest.mark.parametrize("value,expected", [(None, True), (" OFF ", False), (" On ", True), ("treu", None)])
def test_mcp_maintenance_worker_flags_reject_typos_at_startup(name, value, expected):
    environment = os.environ.copy()
    environment.pop(name, None)
    if value is not None:
        environment[name] = value
    result = subprocess.run(
        [sys.executable, "-c", f"from agentflow_core.config import settings; print(settings.{name})"],
        cwd=Path(__file__).parents[3],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    if expected is None:
        assert result.returncode == 1
        assert f"{name} must be a boolean value" in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip().splitlines()[-1] == str(expected)


@pytest.mark.parametrize("value,expected", [(None, False), (" On ", True), (" OFF ", False), ("treu", None)])
def test_litellm_debug_is_a_validated_startup_setting(value, expected):
    result = _import_with_env(
        "from agentflow_core.config.settings import LITELLM_DEBUG; print(LITELLM_DEBUG)", LITELLM_DEBUG=value
    )
    if expected is None:
        assert result.returncode == 1
        assert "LITELLM_DEBUG must be a boolean value" in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip().splitlines()[-1] == str(expected)


@pytest.mark.parametrize(
    "name,value",
    [
        ("DB_TENANT_SWEEP_INTERVAL_SECONDS", "nan"),
        ("DB_ADMISSION_TIMEOUT_SECONDS", "inf"),
        ("MAX_TENANT_DATABASE_INSTANCES", "0"),
    ],
)
def test_invalid_tenant_registry_bounds_refuse_production_connection_startup(name, value):
    """Reject a spin-prone sweep clock, unlimited admission wait, or unusable tenant cache before serving."""
    result = _import_with_env("import agentflow_core.database.connection", **{name: value})
    assert result.returncode == 1
    assert name in result.stderr


def test_tenant_registry_config_preserves_explicit_values_and_zero_shutdown():
    result = _import_with_env(
        "from agentflow_core.database.connection import MAX_TENANT_DATABASE_INSTANCES, _tenant_database_registry; "
        "s=_tenant_database_registry.settings; "
        "print(MAX_TENANT_DATABASE_INSTANCES,s.admission_timeout_seconds,s.shutdown_timeout_seconds,"
        "s.tenant_admission_limit)",
        MAX_TENANT_DATABASE_INSTANCES="7",
        DB_ADMISSION_TIMEOUT_SECONDS="0.125",
        DB_REGISTRY_SHUTDOWN_TIMEOUT_SECONDS="0",
        DB_POOL_SIZE="1",
        DB_MAX_OVERFLOW="10",
        DB_PROCESS_ADMISSION_LIMIT="4",
        DB_TENANT_ADMISSION_LIMIT=None,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "7 0.125 0.0 4"


@pytest.mark.parametrize(
    "name,value",
    [("SSE_HEARTBEAT_INTERVAL_SECONDS", "nan"), ("SSE_CONNECTION_SLOT_TTL_SECONDS", "0")],
)
def test_invalid_sse_timers_refuse_stream_startup(name, value):
    result = _import_with_env("import agentflow_core.streaming.response", **{name: value})
    assert result.returncode == 1
    assert name in result.stderr


_SSE_CAPS = (
    "from agentflow_core.streaming.capacity import sse_capacity; "
    "print(sse_capacity.limits.per_replica,sse_capacity.limits.fleet)"
)


def test_sse_timer_overrides_and_zero_capacity_keep_their_existing_contract():
    result = _import_with_env(
        "from agentflow_core.streaming.response import DEFAULT_SSE_HEARTBEAT_INTERVAL; "
        "from agentflow_core.streaming.capacity import _DISTRIBUTED_SSE_SLOT_TTL_SECONDS,sse_capacity; "
        "print(DEFAULT_SSE_HEARTBEAT_INTERVAL,_DISTRIBUTED_SSE_SLOT_TTL_SECONDS,sse_capacity.limits.per_replica)",
        SSE_HEARTBEAT_INTERVAL_SECONDS="0.125",
        SSE_CONNECTION_SLOT_TTL_SECONDS="2100",
        MAX_SSE_CONNECTIONS=None,
        MAX_SSE_CONNECTIONS_PER_REPLICA="0",
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "0.125 2100 0"


def test_sse_caps_default_to_two_hundred_per_replica_and_fleet():
    result = _import_with_env(
        _SSE_CAPS, MAX_SSE_CONNECTIONS=None, MAX_SSE_CONNECTIONS_PER_REPLICA=None, MAX_SSE_CONNECTIONS_FLEET=None
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "200 200"
    assert "config.deprecated_setting" not in result.stdout + result.stderr


def test_deprecated_max_sse_connections_sets_both_caps_and_warns():
    result = _import_with_env(
        _SSE_CAPS, MAX_SSE_CONNECTIONS="7", MAX_SSE_CONNECTIONS_PER_REPLICA=None, MAX_SSE_CONNECTIONS_FLEET=None
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "7 7"
    assert "MAX_SSE_CONNECTIONS is deprecated" in result.stdout + result.stderr


def test_split_sse_caps_override_the_deprecated_alias():
    result = _import_with_env(
        _SSE_CAPS, MAX_SSE_CONNECTIONS="7", MAX_SSE_CONNECTIONS_PER_REPLICA="40", MAX_SSE_CONNECTIONS_FLEET="400"
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "40 400"


def test_negative_sse_cap_refuses_startup():
    result = _import_with_env("import agentflow_core.config.settings", MAX_SSE_CONNECTIONS_FLEET="-1")
    assert result.returncode == 1
    assert "MAX_SSE_CONNECTIONS_FLEET must be at least 0" in result.stderr


@pytest.mark.parametrize(
    "name",
    ["LLM_BUDGET_PER_USER_ENABLED_DEFAULT", "LLM_REQUEST_SNAPSHOT_ENABLED", "USAGE_METRICS_SHARED_GATE"],
)
def test_budget_capture_and_reporting_switches_reject_ambiguous_startup_values(name):
    result = subprocess.run(
        [sys.executable, "-c", "import agentflow_core.config.settings"],
        cwd=Path(__file__).parents[3],
        env={**os.environ, name: "treu", "PYTHON_DOTENV_DISABLED": "1"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert f"{name} must be a boolean value" in result.stderr


@pytest.mark.parametrize("value,enabled", [(None, True), ("", True), ("false", False)])
def test_user_budget_default_preserves_policy_cap_and_explicit_disable(value, enabled):
    from decimal import Decimal
    import json

    environment = {**os.environ, "PYTHON_DOTENV_DISABLED": "1", "LLM_BUDGET_PER_USER": "17.5"}
    environment.pop("LLM_BUDGET_PER_USER_ENABLED_DEFAULT", None)
    if value is not None:
        environment["LLM_BUDGET_PER_USER_ENABLED_DEFAULT"] = value
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import json; from agentflow_core.budget.policy_defaults import registered_budget_policy_default; "
                "p=registered_budget_policy_default('default'); "
                "print(json.dumps([p.user_budget_enabled,p.model_dump(mode='json')['user_monthly_cap_usd']]))"
            ),
        ],
        cwd=Path(__file__).parents[3],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    actual_enabled, cap = json.loads(result.stdout.strip().splitlines()[-1])
    assert actual_enabled is enabled
    assert (Decimal(cap) if cap is not None else None) == (Decimal("17.5") if enabled else None)


def test_zero_goal_job_retry_budget_refuses_startup_before_a_failed_wake_is_stranded():
    result = _import_with_env("import agentflow_core.config.settings", GOAL_BACKGROUND_JOB_MAX_ATTEMPTS="0")
    assert result.returncode != 0
    assert "GOAL_BACKGROUND_JOB_MAX_ATTEMPTS must be a positive integer" in result.stderr


@pytest.mark.parametrize("value", ["0", "-1"])
def test_invalid_tool_pool_size_refuses_startup_before_first_tool_dispatch(value):
    result = _import_with_env("import agentflow_core.config.settings", TOOL_THREADPOOL_MAX_WORKERS=value)
    assert result.returncode != 0
    assert "TOOL_THREADPOOL_MAX_WORKERS must be a positive integer" in result.stderr


def test_explicit_tool_pool_size_allows_native_dispatch():
    # Sandboxed JavaScript runs on async SugarBun workers, so it takes no thread from this pool.
    result = _import_with_env(
        "from agentflow_core.config.settings import TOOL_THREADPOOL_MAX_WORKERS; "
        "from agentflow_core.tools.tool_pool import get_tool_executor; "
        "assert TOOL_THREADPOOL_MAX_WORKERS == 7; "
        "assert get_tool_executor().submit(lambda: 'native').result(timeout=2) == 'native'",
        TOOL_THREADPOOL_MAX_WORKERS="7",
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("name", ["CUSTOMER_TOOLKITS_ENABLED", "CUSTOMER_TOOLKITS_REQUIRE_SANDBOX_RUNNER"])
def test_malformed_toolkit_policy_refuses_startup_instead_of_weakening_sandbox(name):
    result = _import_with_env("import agentflow_core.config.settings", **{name: "ture"})
    assert result.returncode == 1
    assert name in result.stderr
    assert "must be a boolean value" in result.stderr


@pytest.mark.parametrize("name", ["SEMAPHORE_LIMIT", "AGENTFLOW_TOOL_EVENT_MAX_CHARS", "QUESTION_TIMEOUT_SECONDS"])
def test_invalid_tool_capacity_or_question_timeout_refuses_startup(name):
    result = _import_with_env("import agentflow_core.config.settings", **{name: "0"})
    assert result.returncode == 1
    assert name in result.stderr
    assert "greater_than" in result.stderr


@pytest.mark.parametrize(
    "name,value,error",
    [
        ("CORS_ALLOWED_ORIGIN_REGEX", "[", "valid regular expression"),
        ("LOG_LEVEL", "debugg", "literal_error"),
    ],
)
def test_invalid_http_process_configuration_refuses_startup(name, value, error):
    result = _import_with_env("import agentflow_core.config.settings", **{name: value})
    assert result.returncode == 1
    assert name in result.stderr
    assert error in result.stderr


@pytest.mark.parametrize(
    "name,value",
    [
        ("AGENTFLOW_ENABLE_PUBLIC_DOCS", "perhaps"),
        ("BATCH_WORKER_POLL_INTERVAL_SECONDS", "nan"),
        ("WEB_CONCURRENCY", "several"),
        ("ANTHROPIC_CONVERSATION_HISTORY_CACHE_TTL", "24h"),
        ("WORKER_MODE", "unattended"),
        ("INTERIM_WAKE_CONCURRENCY", "0"),
        ("AGENTFLOW_FIRST_PARTY_MODULES", "unknown.pack"),
        ("AGENTFLOW_FIRST_PARTY_MODULES", "agentflow_core.first_party.brand,agentflow_core.first_party.brand"),
        ("AGENTFLOW_FIRST_PARTY_MODULES", " agentflow_core.first_party.brand"),
        ("AGENTFLOW_FIRST_PARTY_MODULES", "agentflow_core.first_party.brand,"),
    ],
)
def test_invalid_operational_settings_prevent_cold_start(name: str, value: str):
    """Bad deployment knobs must fail before consumers can choose private fallbacks."""
    result = subprocess.run(
        [sys.executable, "-c", "from agentflow_core.config.settings import settings; print('ready')"],
        cwd=Path(__file__).parents[3],
        env={**os.environ, name: value},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert name in result.stderr
    assert "ready" not in result.stdout


@pytest.mark.parametrize(
    ("setting", "replacement"),
    [
        ("AGENTFLOW_FIRST_PARTY_MODULES", "agentflow_core.first_party.brand"),
        ("AGENTFLOW_AGENT_PACKAGES", "agentflow_core.bundled.agents"),
        ("AGENTFLOW_TOOL_PACKAGES", "agentflow_core.bundled.tools"),
    ],
)
def test_removed_package_setting_names_replacement(setting: str, replacement: str):
    from agentflow_core._legacy_names import old_name

    legacy = old_name(replacement)
    result = _import_with_env("import agentflow_core.config.settings", **{setting: legacy})
    assert result.returncode == 1
    assert f"ValueError: {setting}: replace {legacy!r} with {replacement!r}" in result.stderr
