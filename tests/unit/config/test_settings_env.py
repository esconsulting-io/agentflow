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


@pytest.mark.parametrize("value, expected", [(None, "False"), ("false", "False"), ("true", "True"), ("invalid", None)])
def test_chat_budget_enforcement_requires_explicit_opt_in(value, expected):
    environment = os.environ.copy()
    name = "AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED"
    environment.pop(name, None)
    if value is not None:
        environment[name] = value
    result = subprocess.run(
        [sys.executable, "-c", f"from config import settings; print(settings.{name})"],
        cwd=Path(__file__).parents[3],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    if expected is None:
        assert result.returncode != 0
        assert f"{name} must be true or false" in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip().splitlines()[-1] == expected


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
        [sys.executable, "-c", f"from config import settings; print(settings.{name})"],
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
        [sys.executable, "-c", f"from config import settings; print(settings.{name})"],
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
                "from config import settings; "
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


@pytest.mark.parametrize(("value", "expected"), [("true", True), ("false", False)])
@pytest.mark.parametrize("setting_name", _SLEEP_TIME_SETTINGS)
def test_sleep_time_maintenance_accepts_exact_boolean_values(monkeypatch, setting_name, value, expected):
    from config import settings as config_settings

    monkeypatch.setenv(setting_name, value)
    assert config_settings._sleep_time_switch(setting_name) is expected


@pytest.mark.parametrize("setting_name", _SLEEP_TIME_SETTINGS)
def test_sleep_time_maintenance_rejects_ambiguous_values(monkeypatch, setting_name):
    from config import settings as config_settings

    monkeypatch.setenv(setting_name, "TRUE")
    with pytest.raises(ValueError, match=f"{setting_name} must be exactly true or false"):
        config_settings._sleep_time_switch(setting_name)


def test_env_bool_uses_default_for_unset_or_blank_values(monkeypatch):
    from config import settings as config_settings

    monkeypatch.delenv("AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED", raising=False)
    assert config_settings._env_bool("AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED", default=True) is True

    monkeypatch.setenv("AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED", "")
    assert config_settings._env_bool("AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED", default=False) is False


def test_env_bool_rejects_ambiguous_values(monkeypatch):
    from config import settings as config_settings

    monkeypatch.setenv("AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED", "maybe")
    with pytest.raises(ValueError, match="AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED"):
        config_settings._env_bool("AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED", default=True)


def test_runtime_scope_partitioning_activation_requires_confirmed_drain(monkeypatch):
    from config import settings as config_settings

    monkeypatch.setenv("RUNTIME_SCOPE_PARTITIONING_ENABLED", "true")
    monkeypatch.setenv("RUNTIME_SCOPE_PARTITIONING_DRAIN_CONFIRMED", "false")
    with pytest.raises(ValueError, match="requires.*DRAIN_CONFIRMED=true"):
        config_settings._runtime_scope_partitioning_activation()

    monkeypatch.setenv("RUNTIME_SCOPE_PARTITIONING_DRAIN_CONFIRMED", "true")
    assert config_settings._runtime_scope_partitioning_activation() == (True, True)


def test_platform_catalog_credential_providers_require_explicit_exact_provider_ids(monkeypatch):
    from config import settings as config_settings

    monkeypatch.delenv("AGENTFLOW_PLATFORM_CATALOG_CREDENTIAL_PROVIDERS", raising=False)
    assert config_settings._platform_catalog_credential_providers() == frozenset()

    monkeypatch.setenv("AGENTFLOW_PLATFORM_CATALOG_CREDENTIAL_PROVIDERS", "anthropic,openai,openrouter,xai")
    assert config_settings._platform_catalog_credential_providers() == frozenset(
        {"anthropic", "openai", "openrouter", "xai"}
    )

    for invalid in ("openai, openrouter", "OpenAI", "bedrock", "openai,openai", ",openai"):
        monkeypatch.setenv("AGENTFLOW_PLATFORM_CATALOG_CREDENTIAL_PROVIDERS", invalid)
        with pytest.raises(ValueError, match="AGENTFLOW_PLATFORM_CATALOG_CREDENTIAL_PROVIDERS"):
            config_settings._platform_catalog_credential_providers()


def test_bounded_positive_int_env_rejects_cleanup_limits_above_hard_cap(monkeypatch):
    from config import settings as config_settings

    monkeypatch.setenv("RUNTIME_SCOPE_POLICY_SNAPSHOT_CLEANUP_BATCH_SIZE", "5001")
    with pytest.raises(ValueError, match="at most 5000"):
        config_settings._bounded_positive_int_env(
            "RUNTIME_SCOPE_POLICY_SNAPSHOT_CLEANUP_BATCH_SIZE", "1000", maximum=5000
        )


def test_goal_judge_settings_reject_invalid_contracts(monkeypatch):
    from config import settings as config_settings

    result = subprocess.run(
        [sys.executable, "-c", "import config.settings"],
        cwd=Path(__file__).parents[3],
        env={**os.environ, "GOAL_JUDGE_MODE": "sometimes"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "GOAL_JUDGE_MODE must be one of always, sample, off" in result.stderr

    monkeypatch.setenv("GOAL_JUDGE_SAMPLE_RATE", "1.1")
    with pytest.raises(ValueError, match=r"GOAL_JUDGE_SAMPLE_RATE must be a float in \[0.0, 1.0\]"):
        config_settings._unit_fraction_env("GOAL_JUDGE_SAMPLE_RATE", "0.2")


@pytest.mark.parametrize("invalid_value", ["nan", "inf", "-1"])
def test_llm_budget_caps_reject_non_finite_and_non_positive_values(monkeypatch, invalid_value):
    """``float()`` happily returns inf/nan, and either one silently disables enforcement."""
    from config import settings as config_settings

    setting_name = "LLM_BUDGET_PER_TENANT"
    monkeypatch.setenv(setting_name, invalid_value)
    with pytest.raises(ValueError, match=f"{setting_name} must be a finite float greater than 0"):
        config_settings._positive_finite_float_env(setting_name, "100.0")


@pytest.mark.parametrize("setting_name", ["LLM_BUDGET_PER_TENANT", "LLM_BUDGET_PER_USER"])
def test_llm_budget_cap_of_infinity_fails_startup(setting_name):
    """The rejection must land at import, not at the first budget preflight of the day."""
    result = subprocess.run(
        [sys.executable, "-c", "import config.settings"],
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
    from config.settings import Settings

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
        [sys.executable, "-c", "from config import settings; print(settings.WEB_BASE_URL)"],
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
        [sys.executable, "-c", f"from config import settings; print(settings.{name})"],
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
        "from framework.goals.feature_policy import is_goal_feature_enabled as on; "
        'print(f\'contoso={on("contoso")} fabrikam={on("fabrikam")}\')',
        GOAL_FEATURE_TENANT_ALLOWLIST=value,
    )
    if expected is None:
        assert result.returncode != 0
        assert "GOAL_FEATURE_TENANT_ALLOWLIST" in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip().splitlines()[-1] == expected


_LEGACY_CLAIM_PROBE = (
    "from app.middleware.auth0_middleware import parse_special_keys; "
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
    result = _import_with_env("import config.settings", **{name: value})

    assert result.returncode != 0
    assert name in result.stderr
