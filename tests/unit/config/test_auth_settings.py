"""Caller-auth configuration: trusted-issuer entries, renamed settings, overlaps and the production guard."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

from pydantic import SecretStr
import pytest

from agentflow_core.app.middleware.auth.principals import AUTH_SERVICE_PROVIDER
from agentflow_core.config.auth_issuers import (
    M2M_ISSUERS_SETTING,
    RESERVED_PROVIDER_LABELS,
    USER_ISSUERS_SETTING,
    IssuerEntry,
    MachineClaimRule,
    parse_issuer_entries,
    parse_tenant_claim,
)
from agentflow_core.config.auth_settings import (
    IssuerOverlap,
    check_renamed_auth_settings,
    resolve_claim_names,
    validate_auth_configuration,
)
from agentflow_core.config.auth_static import StaticKeyConfiguration, StaticKeyIssuer, static_key_issuer
import agentflow_core.config.settings as settings_module
from agentflow_core.config.settings import Settings
from agentflow_core.evals.actor import EVAL_ACTOR_PROVIDER
from agentflow_core.identity.principal import EVALUATION_SERVICE_IDENTITY, LOCAL_DEV_PROVIDER
from agentflow_core.utils.principal_ref import SLACK_BOT_PROVIDER, TEAMS_BOT_PROVIDER

ISSUER = "https://idp.example.test/realms/acme"
STATIC_KEY_FIELDS = tuple(StaticKeyConfiguration.__annotations__)
STATIC_SECRET = "static-key-secret-for-tests-only"  # exactly the 32-byte minimum


def _user_entries(entries: list[dict], *, local_development: bool = False, production_like: bool = False):
    return parse_issuer_entries(
        json.dumps(entries),
        setting_name=USER_ISSUERS_SETTING,
        machine=False,
        local_development=local_development,
        production_like=production_like,
    )


def _m2m_entries(entries: list[dict], *, shared: frozenset[str] = frozenset()):
    return parse_issuer_entries(
        json.dumps(entries),
        setting_name=M2M_ISSUERS_SETTING,
        machine=True,
        shared_issuers=shared,
        local_development=False,
        production_like=False,
    )


def _entry(**fields) -> dict:
    return {"issuer": ISSUER, "audiences": ["agentflow-api"], "provider": "keycloak", **fields}


# --- issuer entries ---------------------------------------------------------------------------------------------------


def test_an_issuer_entry_parses_every_field():
    (entry,) = _user_entries(
        [
            _entry(
                jwks_url="https://keys.example.test/certs",
                algorithms=["RS256", "ES256"],
                tenant_claim=["https://example.test/", "tenant"],
            )
        ]
    )

    assert entry == IssuerEntry(
        issuer=ISSUER,
        audiences=("agentflow-api",),
        provider="keycloak",
        algorithms=("RS256", "ES256"),
        jwks_url="https://keys.example.test/certs",
        discovery=False,
        tenant_claim=("https://example.test/", "tenant"),
        machine_when=None,
    )


def test_an_issuer_entry_defaults_to_rs256_and_the_issuers_well_known_key_set():
    (entry,) = _user_entries([_entry()])

    assert (entry.algorithms, entry.jwks_url, entry.discovery, entry.tenant_claim) == (("RS256",), None, False, None)


@pytest.mark.parametrize(
    "raw, message",
    [
        ("not json", "must be valid JSON"),
        ("{}", "must be a non-empty JSON array"),
        ("[]", "must be a non-empty JSON array"),
        (json.dumps([_entry(unknown=True)]), "unknown key; the allowed keys are issuer, audiences, provider"),
        (json.dumps([_entry(jwks_url=None)]), "omit optional fields instead of setting them to null: jwks_url"),
        (
            '[{"issuer": "https://a.test", "issuer": "https://b.test", "audiences": ["x"], "provider": "p"}]',
            "repeats a key",
        ),
        (json.dumps([_entry(audiences=[])]), "audiences"),
        (json.dumps([_entry(audiences=["api", "api"])]), "audiences must not repeat"),
        (json.dumps([_entry(audiences=[" api"])]), "audiences must be non-empty strings without surrounding"),
        (json.dumps([_entry(audiences="api")]), "audiences"),
        (json.dumps([_entry(discovery="true")]), "discovery"),
        (json.dumps([_entry(provider="Auth0")]), "provider must match"),
        (json.dumps([_entry(provider="")]), "provider must match"),
        (json.dumps([_entry(provider="agentflow-auth")]), "reserved for AgentFlow's own identities"),
        (json.dumps([_entry(provider="slack")]), "reserved for AgentFlow's own identities"),
        (json.dumps([_entry(provider="agentflow-dev")]), "reserved for AgentFlow's own identities"),
        (json.dumps([_entry(algorithms=["HS256"])]), "algorithms allows only asymmetric"),
        (json.dumps([_entry(algorithms=["RS256", "none"])]), "algorithms allows only asymmetric"),
        (json.dumps([_entry(algorithms=["RS256", "RS256"])]), "algorithms must not repeat"),
        (json.dumps([_entry(jwks_url="https://keys.test/certs", discovery=True)]), "sets both jwks_url and discovery"),
        (json.dumps([_entry(jwks_url="ftp://keys.test/certs")]), "jwks_url must be an absolute http(s) URL"),
        (json.dumps([_entry(jwks_url="https://user:pw@keys.test/certs")]), "jwks_url must be an absolute http(s)"),
        (json.dumps([_entry(jwks_url="https://[broken/certs")]), "jwks_url must be an absolute http(s) URL"),
        (json.dumps([_entry(jwks_url="https://keys.test:port/certs")]), "jwks_url must be an absolute http(s) URL"),
        (json.dumps([_entry(issuer="https://[broken")]), "issuer must be an absolute http(s) URL"),
        (json.dumps([_entry(issuer="http://idp.example.test")]), "issuer must use https"),
        (json.dumps([_entry(issuer="https://idp.example.test?x=1")]), "must not have a query string"),
        (json.dumps([_entry(issuer=" https://idp.example.test")]), "issuer must be an absolute http(s) URL"),
        (json.dumps([_entry(tenant_claim=[])]), "tenant_claim"),
        (json.dumps([_entry(tenant_claim=["a", "b", "c", "d", "e"])]), "tenant_claim"),
        (json.dumps([_entry(tenant_claim=["agentflow", ""])]), "path of 1 to 4 non-empty claim keys"),
        (json.dumps([_entry(), _entry(issuer=f"{ISSUER}/")]), "lists an issuer more than once"),
    ],
)
def test_malformed_issuer_entries_fail_naming_the_variable(raw, message):
    with pytest.raises(RuntimeError, match=USER_ISSUERS_SETTING) as error:
        parse_issuer_entries(
            raw, setting_name=USER_ISSUERS_SETTING, machine=False, local_development=False, production_like=False
        )

    assert message in str(error.value)


def test_machine_when_is_only_accepted_in_the_m2m_list():
    with pytest.raises(RuntimeError, match="unknown key"):
        _user_entries([_entry(machine_when="all")])


def test_an_http_issuer_is_accepted_only_for_loopback_in_local_development():
    entry = _entry(issuer="http://localhost:8080/realms/acme")

    assert _user_entries([entry], local_development=True)[0].issuer == "http://localhost:8080/realms/acme"
    with pytest.raises(RuntimeError, match="issuer must use https"):
        _user_entries([entry], local_development=False)
    with pytest.raises(RuntimeError, match="issuer must use https"):
        _user_entries([_entry(issuer="http://idp.example.test")], local_development=True)


@pytest.mark.parametrize(
    "jwks_url, production_like, accepted",
    [
        ("http://keycloak:8080/realms/acme/protocol/openid-connect/certs", True, True),
        ("http://10.1.2.3/certs", True, True),
        ("http://keys.example.test/certs", True, False),
        ("http://8.8.8.8/certs", True, False),
        ("http://keys.example.test/certs", False, True),
    ],
)
def test_an_http_jwks_url_in_production_is_accepted_only_for_a_private_host(jwks_url, production_like, accepted):
    def parse():
        return _user_entries([_entry(jwks_url=jwks_url)], production_like=production_like)

    if accepted:
        assert parse()[0].jwks_url == jwks_url
    else:
        with pytest.raises(RuntimeError, match="jwks_url must use https in production-like environments"):
            parse()


def test_an_m2m_only_issuer_treats_every_token_as_a_machine_credential():
    (entry,) = _m2m_entries([_entry()])

    assert entry.machine_when == "all"


def test_an_issuer_shared_with_the_user_list_must_say_which_tokens_are_machine_credentials():
    shared = frozenset({ISSUER})

    with pytest.raises(RuntimeError, match="must set machine_when"):
        _m2m_entries([_entry()], shared=shared)
    with pytest.raises(RuntimeError, match='cannot use machine_when "all"'):
        _m2m_entries([_entry(machine_when="all")], shared=shared)
    (claim_rule,) = _m2m_entries(
        [_entry(machine_when={"claim": "azp_type", "in": ["service", "daemon"]})], shared=shared
    )
    (auth0_rule,) = _m2m_entries([_entry(machine_when="auth0_client_credentials")], shared=shared)

    assert claim_rule.machine_when == MachineClaimRule(claim="azp_type", values=frozenset({"service", "daemon"}))
    assert auth0_rule.machine_when == "auth0_client_credentials"


@pytest.mark.parametrize(
    "machine_when",
    ["sometimes", {"claim": "azp_type"}, {"claim": "azp_type", "in": []}, {"claim": "", "in": ["x"]}],
)
def test_malformed_machine_when_rules_are_rejected(machine_when):
    with pytest.raises(RuntimeError, match=M2M_ISSUERS_SETTING):
        _m2m_entries([_entry(machine_when=machine_when)])


@pytest.mark.parametrize(
    "raw, path",
    [('["tenant"]', ("tenant",)), ('["agentflow", "tenant"]', ("agentflow", "tenant")), ('["a.b/c"]', ("a.b/c",))],
)
def test_the_tenant_claim_is_a_literal_key_path(raw, path):
    assert parse_tenant_claim(raw) == path


@pytest.mark.parametrize("raw", ['"tenant"', "[]", '[""]', '["a", 1]', '["a","b","c","d","e"]', "tenant"])
def test_a_malformed_tenant_claim_fails_naming_the_variable(raw):
    with pytest.raises(RuntimeError, match="AGENTFLOW_AUTH_TENANT_CLAIM"):
        parse_tenant_claim(raw)


# --- renamed settings -------------------------------------------------------------------------------------------------


def _import_settings(**environment: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", "import agentflow_core.config.settings"],
        cwd=Path(__file__).parents[3],
        env={**os.environ, "PYTHON_DOTENV_DISABLED": "1", **environment},
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.protected_behavior("auth-deprecated-setting-and-replacement-conflict")
@pytest.mark.parametrize(
    "legacy, replacement",
    [
        ("AUTH0_USER_TRUSTED_ISSUER_AUDIENCES", USER_ISSUERS_SETTING),
        ("AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES", M2M_ISSUERS_SETTING),
        ("AUTH0_ALGORITHMS", USER_ISSUERS_SETTING),
        ("AUTH0_ALGORITHMS", M2M_ISSUERS_SETTING),
        ("AUTH0_M2M_REQUIRED_SCOPE", "AGENTFLOW_AUTH_M2M_REQUIRED_SCOPE"),
        ("AUTH0_M2M_DELEGATION_REQUIRED_SCOPE", "AGENTFLOW_AUTH_M2M_DELEGATION_REQUIRED_SCOPE"),
    ],
)
def test_a_deprecated_setting_and_its_replacement_in_the_environment_fail_naming_both(legacy, replacement):
    check_renamed_auth_settings({legacy})
    check_renamed_auth_settings({replacement})

    with pytest.raises(RuntimeError) as error:
        check_renamed_auth_settings({legacy, replacement, "UNRELATED"})

    assert legacy in str(error.value)
    assert replacement in str(error.value)


@pytest.mark.parametrize("legacy_name", ["AUTH0_M2M_DELEGATION_REQUIRED_SCOPE", "auth0_m2m_delegation_required_scope"])
def test_startup_fails_when_a_scope_is_set_under_both_names_even_at_its_default(legacy_name):
    """Present, not "differs from the default"; Settings reads names case-insensitively, so the check does too."""
    result = _import_settings(
        **{legacy_name: "agentflow:delegate", "AGENTFLOW_AUTH_M2M_DELEGATION_REQUIRED_SCOPE": "agentflow:delegate"}
    )

    assert result.returncode != 0
    assert (
        "AUTH0_M2M_DELEGATION_REQUIRED_SCOPE is deprecated and replaced by AGENTFLOW_AUTH_M2M_DELEGATION_REQUIRED_SCOPE"
        in result.stderr
    )


@pytest.mark.protected_behavior("agent-mcp-login-setting-families-conflict")
@pytest.mark.parametrize(
    "deprecated, current",
    [
        ({"AGENT_MCP_AUTH0_ISSUER": f"{ISSUER}/"}, {"AGENT_MCP_OIDC_ISSUER": ISSUER}),
        # One leftover variable of the other family is enough, even empty, at its default or in lower case.
        ({"agent_mcp_auth0_audience": ""}, {"AGENT_MCP_OIDC_SCOPES": "openid profile email offline_access"}),
    ],
    ids=["issuers", "leftover"],
)
def test_startup_fails_when_both_agent_mcp_login_families_are_set_naming_every_variable(deprecated, current):
    result = _import_settings(**deprecated, **current)

    assert result.returncode != 0
    message = result.stderr.strip().splitlines()[-1]
    assert message.startswith("RuntimeError: ")
    for name in (*deprecated, *current):
        assert name.upper() in message


def test_auth0_algorithms_may_stay_while_one_deprecated_trust_list_remains():
    check_renamed_auth_settings({"AUTH0_ALGORITHMS", USER_ISSUERS_SETTING, "AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES"})

    with pytest.raises(RuntimeError, match="applies only to the deprecated"):
        check_renamed_auth_settings({"AUTH0_ALGORITHMS", USER_ISSUERS_SETTING, M2M_ISSUERS_SETTING})


def test_a_deprecated_scope_name_still_configures_its_replacement_and_survives_a_settings_rebuild():
    configured = Settings(_env_file=None, AUTH0_M2M_REQUIRED_SCOPE="agentflow:service")
    rebuilt = Settings(_env_file=None, **configured.model_dump())

    assert configured.AGENTFLOW_AUTH_M2M_REQUIRED_SCOPE == "agentflow:service"
    assert rebuilt.AGENTFLOW_AUTH_M2M_REQUIRED_SCOPE == "agentflow:service"


@pytest.mark.parametrize("value", ["", " agentflow:service", "agentflow:service "])
def test_new_scope_settings_reject_empty_or_padded_values(value):
    with pytest.raises(ValueError, match="AGENTFLOW_AUTH_M2M_REQUIRED_SCOPE"):
        Settings(_env_file=None, AGENTFLOW_AUTH_M2M_REQUIRED_SCOPE=value)


_UNSET_CLAIM_NAMES = dict.fromkeys(
    [
        "AGENTFLOW_AUTH_CLAIM_NAMESPACE",
        "AUTH0_CLAIM_NAMESPACE",
        "AGENTFLOW_AUTH_CLAIM_KEY",
        "AUTH0_CLAIM_KEY",
        "AGENTFLOW_AUTH_FALLBACK_CLAIM_KEY",
        "AUTH0_LEGACY_CLAIM_KEY",
        "AGENTFLOW_AUTH_FALLBACK_CLAIM_NAMESPACES",
        "AUTH0_LEGACY_CLAIM_NAMESPACES",
    ]
)


def test_unset_claim_names_keep_the_defaults():
    names = resolve_claim_names(_UNSET_CLAIM_NAMES)

    assert (names.namespace, names.key, names.fallback_key, names.fallback_namespaces) == (
        "https://useagentflow.co/",
        "agentflow",
        None,
        (),
    )
    assert names.deprecated_names_in_use == ()


@pytest.mark.parametrize(
    "legacy, replacement, value, field, expected",
    [
        ("AUTH0_CLAIM_NAMESPACE", "AGENTFLOW_AUTH_CLAIM_NAMESPACE", "https://claims.test/", "namespace", None),
        ("AUTH0_CLAIM_KEY", "AGENTFLOW_AUTH_CLAIM_KEY", "custom", "key", None),
        ("AUTH0_LEGACY_CLAIM_KEY", "AGENTFLOW_AUTH_FALLBACK_CLAIM_KEY", "legacy", "fallback_key", None),
        (
            "AUTH0_LEGACY_CLAIM_NAMESPACES",
            "AGENTFLOW_AUTH_FALLBACK_CLAIM_NAMESPACES",
            "https://a.test/,https://b.test/",
            "fallback_namespaces",
            ("https://a.test/", "https://b.test/"),
        ),
    ],
)
def test_each_renamed_claim_setting_accepts_either_name_but_not_both(legacy, replacement, value, field, expected):
    expected = value if expected is None else expected

    by_legacy = resolve_claim_names({**_UNSET_CLAIM_NAMES, legacy: value})
    by_replacement = resolve_claim_names({**_UNSET_CLAIM_NAMES, replacement: value})

    assert getattr(by_legacy, field) == getattr(by_replacement, field) == expected
    assert by_legacy.deprecated_names_in_use == (legacy,)
    assert by_replacement.deprecated_names_in_use == ()
    with pytest.raises(RuntimeError) as error:
        resolve_claim_names({**_UNSET_CLAIM_NAMES, legacy: value, replacement: value})
    assert legacy in str(error.value)
    assert replacement in str(error.value)


@pytest.mark.parametrize(
    "name, value",
    [
        ("AGENTFLOW_AUTH_CLAIM_NAMESPACE", "useagentflow"),
        ("AGENTFLOW_AUTH_CLAIM_NAMESPACE", "https://[broken/"),
        ("AGENTFLOW_AUTH_CLAIM_NAMESPACE", " https://claims.test/"),
        ("AGENTFLOW_AUTH_CLAIM_KEY", ""),
        ("AGENTFLOW_AUTH_CLAIM_KEY", "agentflow "),
        ("AGENTFLOW_AUTH_FALLBACK_CLAIM_KEY", ""),
        ("AGENTFLOW_AUTH_FALLBACK_CLAIM_NAMESPACES", "https://a.test"),
        ("AGENTFLOW_AUTH_FALLBACK_CLAIM_NAMESPACES", "https://a.test/,https://a.test/"),
    ],
)
def test_malformed_claim_names_fail_naming_the_variable(name, value):
    with pytest.raises(RuntimeError, match=name):
        resolve_claim_names({**_UNSET_CLAIM_NAMES, name: value})


def test_startup_fails_when_a_claim_name_is_set_under_both_names():
    result = _import_settings(AUTH0_CLAIM_KEY="a", AGENTFLOW_AUTH_CLAIM_KEY="a")

    assert result.returncode != 0
    assert "AUTH0_CLAIM_KEY is deprecated and replaced by AGENTFLOW_AUTH_CLAIM_KEY" in result.stderr


# --- verifier overlaps ------------------------------------------------------------------------------------------------


def _configuration(**values) -> SimpleNamespace:
    fields = {
        "model_fields_set": set(),
        "AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS": None,
        "AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS": None,
        "AGENTFLOW_AUTH_TENANT_CLAIM": None,
        **dict.fromkeys(STATIC_KEY_FIELDS),
        "AGENTFLOW_ADMIN_AUTH_PROVIDER": "default",
        "AGENTFLOW_MACHINE_AUTH_PROVIDER": "default",
        "AUTH0_USER_TRUSTED_ISSUER_AUDIENCES": None,
        "AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES": None,
        "AUTH_SERVICE_ISSUER": None,
        "AGENTFLOW_RUNTIME_SESSION_ISSUER": None,
        "AGENT_MCP_PUBLIC_BASE_URL": None,
        "AGENT_MCP_SERVER_ENABLED": False,
        "AGENT_MCP_OIDC_ISSUER": None,
        "AGENT_MCP_AUTH0_ISSUER": None,
    }
    return SimpleNamespace(**{**fields, **values})


def _validate(configuration: SimpleNamespace) -> tuple[IssuerOverlap, ...]:
    return validate_auth_configuration(configuration, local_development=False, production_like=False)


@pytest.mark.protected_behavior("auth-issuer-belongs-to-one-verifier")
@pytest.mark.parametrize(
    "list_setting, other_setting",
    [
        (USER_ISSUERS_SETTING, "AUTH_SERVICE_ISSUER"),
        (USER_ISSUERS_SETTING, "AGENTFLOW_RUNTIME_SESSION_ISSUER"),
        (M2M_ISSUERS_SETTING, "AGENT_MCP_PUBLIC_BASE_URL"),
    ],
)
def test_a_new_trust_list_naming_another_verifiers_issuer_fails_naming_both(list_setting, other_setting):
    configuration = _configuration(**{list_setting: json.dumps([_entry()]), other_setting: f"{ISSUER}/"})

    with pytest.raises(RuntimeError) as error:
        _validate(configuration)

    assert list_setting in str(error.value)
    assert other_setting in str(error.value)


def test_a_deprecated_trust_list_naming_the_broker_issuer_only_warns():
    configuration = _configuration(
        AUTH0_USER_TRUSTED_ISSUER_AUDIENCES=f"{ISSUER}/|agentflow-api",
        AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES=f"{ISSUER}/|agentflow-api",
        AUTH_SERVICE_ISSUER=ISSUER,
    )

    assert _validate(configuration) == tuple(
        IssuerOverlap(setting=setting, other_setting="AUTH_SERVICE_ISSUER", issuer=ISSUER)
        for setting in ("AUTH0_USER_TRUSTED_ISSUER_AUDIENCES", "AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES")
    )


def test_one_issuer_may_be_in_the_user_and_m2m_lists_with_a_machine_rule():
    configuration = _configuration(
        AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS=json.dumps([_entry()]),
        AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS=json.dumps([_entry(machine_when={"claim": "azp_type", "in": ["svc"]})]),
    )

    assert _validate(configuration) == ()


def test_an_m2m_issuer_shared_with_the_deprecated_user_list_must_set_a_machine_rule():
    configuration = _configuration(
        AUTH0_USER_TRUSTED_ISSUER_AUDIENCES=f"{ISSUER}|agentflow-api",
        AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS=json.dumps([_entry()]),
    )

    with pytest.raises(RuntimeError, match="must set machine_when"):
        _validate(configuration)


def test_every_provider_label_agentflow_gives_its_own_identities_is_reserved():
    own_labels = {
        AUTH_SERVICE_PROVIDER,
        LOCAL_DEV_PROVIDER,
        EVALUATION_SERVICE_IDENTITY.provider,
        EVAL_ACTOR_PROVIDER,
        "agentflow-operator",
        "slack",
        SLACK_BOT_PROVIDER,
        "teams",
        TEAMS_BOT_PROVIDER,
    }

    assert own_labels == RESERVED_PROVIDER_LABELS


@pytest.mark.parametrize(
    "setting, mcp_issuer, deprecated_user_list, accepted",
    [
        ("AGENT_MCP_OIDC_ISSUER", f"{ISSUER}/", False, True),
        ("AGENT_MCP_OIDC_ISSUER", "https://other.example.test", False, False),
        ("AGENT_MCP_OIDC_ISSUER", f"{ISSUER}/", True, True),
        ("AGENT_MCP_OIDC_ISSUER", "https://other.example.test", True, False),
        ("AGENT_MCP_AUTH0_ISSUER", f"{ISSUER}/", False, True),
        ("AGENT_MCP_AUTH0_ISSUER", "https://other.example.test/", False, False),
        # Deprecated settings on both sides started before this check existed, so they still start.
        ("AGENT_MCP_AUTH0_ISSUER", "https://other.example.test/", True, True),
    ],
)
def test_the_agent_mcp_login_issuer_must_be_a_trusted_user_issuer(setting, mcp_issuer, deprecated_user_list, accepted):
    lists = (
        {"AUTH0_USER_TRUSTED_ISSUER_AUDIENCES": f"{ISSUER}|agentflow-api"}
        if deprecated_user_list
        else {"AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS": json.dumps([_entry()])}
    )
    configuration = _configuration(AGENT_MCP_SERVER_ENABLED=True, **{setting: mcp_issuer}, **lists)

    if accepted:
        assert _validate(configuration) == ()
    else:
        with pytest.raises(RuntimeError, match=f"^{setting} must be one of the issuers"):
            _validate(configuration)


@pytest.mark.parametrize(
    "unchecked",
    [
        {"AGENT_MCP_SERVER_ENABLED": False},
        # The built-in trusted issuers verify nobody here: the provider does.
        {"AGENT_MCP_SERVER_ENABLED": True, "AGENTFLOW_ADMIN_AUTH_PROVIDER": "custom"},
    ],
    ids=["server-disabled", "custom-admin-auth"],
)
def test_the_agent_mcp_login_issuer_is_not_checked_when_the_built_in_verifier_does_not_use_it(unchecked):
    configuration = _configuration(
        AGENT_MCP_OIDC_ISSUER="https://other.example.test",
        AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS=json.dumps([_entry()]),
        **unchecked,
    )

    assert _validate(configuration) == ()


def test_an_invalid_tenant_claim_fails_startup_validation():
    with pytest.raises(RuntimeError, match="AGENTFLOW_AUTH_TENANT_CLAIM"):
        _validate(_configuration(AGENTFLOW_AUTH_TENANT_CLAIM="tenant"))


@pytest.mark.protected_behavior("machine-provider-conflicts-with-built-in-m2m-trust")
@pytest.mark.parametrize(
    "setting, value",
    [
        (M2M_ISSUERS_SETTING, json.dumps([_entry()])),
        ("AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES", f"{ISSUER}|agentflow-api"),
    ],
)
def test_a_custom_machine_provider_and_a_built_in_m2m_list_fail_naming_both(setting, value):
    with pytest.raises(RuntimeError) as error:
        _validate(_configuration(**{setting: value}, AGENTFLOW_MACHINE_AUTH_PROVIDER="acme-machines"))

    assert setting in str(error.value)
    assert "AGENTFLOW_MACHINE_AUTH_PROVIDER" in str(error.value)
    assert "acme-machines" not in str(error.value)


def test_a_custom_machine_provider_works_next_to_user_trust_and_an_empty_m2m_list():
    configuration = _configuration(
        AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS=json.dumps([_entry()]),
        AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS="",
        AGENTFLOW_MACHINE_AUTH_PROVIDER="acme-machines",
    )

    assert _validate(configuration) == ()


# --- production guard -------------------------------------------------------------------------------------------------


@pytest.fixture
def _production(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings_module, "production_like_environment", lambda: True)
    monkeypatch.setattr(settings_module.settings, "LOCAL_DEVELOPMENT", False)
    monkeypatch.setattr(settings_module.settings, "ENCRYPTION_KEY", "configured")
    monkeypatch.setattr(settings_module.settings, "AGENTFLOW_ADMIN_AUTH_PROVIDER", "default")
    monkeypatch.setattr(settings_module.settings, "AGENTFLOW_MACHINE_AUTH_PROVIDER", "default")
    monkeypatch.setattr(settings_module.settings, "AGENTFLOW_LEGACY_M2M_AUTH_ENABLED", True)
    monkeypatch.setattr(settings_module.settings, "AUTH0_USER_TRUSTED_ISSUER_AUDIENCES", None)
    monkeypatch.setattr(settings_module.settings, "AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES", None)
    monkeypatch.setattr(settings_module.settings, "AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS", None)
    monkeypatch.setattr(settings_module.settings, "AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS", None)
    for name in STATIC_KEY_FIELDS:
        monkeypatch.setattr(settings_module.settings, name, None)


@pytest.mark.usefixtures("_production")
def test_production_accepts_the_generic_trusted_issuer_lists(monkeypatch):
    monkeypatch.setattr(settings_module.settings, "AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS", json.dumps([_entry()]))
    monkeypatch.setattr(settings_module.settings, "AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS", json.dumps([_entry()]))

    settings_module._validate_production_security_config()


@pytest.mark.usefixtures("_production")
def test_production_without_trusted_issuers_names_the_generic_settings():
    with pytest.raises(RuntimeError) as error:
        settings_module._validate_production_security_config()

    assert "AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS (or the deprecated AUTH0_USER_TRUSTED_ISSUER_AUDIENCES)" in str(
        error.value
    )
    assert "AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS (or the deprecated AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES)" in str(
        error.value
    )


@pytest.mark.usefixtures("_production")
def test_production_needs_no_m2m_list_with_a_custom_machine_provider_but_still_needs_user_trust(monkeypatch):
    monkeypatch.setattr(settings_module.settings, "AGENTFLOW_MACHINE_AUTH_PROVIDER", "acme-machines")

    with pytest.raises(RuntimeError) as error:
        settings_module._validate_production_security_config()

    assert "AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS" in str(error.value)
    assert "AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS" not in str(error.value)

    monkeypatch.setattr(settings_module.settings, "AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS", json.dumps([_entry()]))
    settings_module._validate_production_security_config()


@pytest.mark.usefixtures("_production")
def test_production_accepts_a_complete_static_key_issuer_as_user_auth_but_not_a_partial_one(monkeypatch):
    monkeypatch.setattr(settings_module.settings, "AGENTFLOW_LEGACY_M2M_AUTH_ENABLED", False)
    for name, value in _static().items():
        monkeypatch.setattr(settings_module.settings, name, value)

    settings_module._validate_production_security_config()

    monkeypatch.setattr(settings_module.settings, "AGENTFLOW_AUTH_STATIC_AUDIENCES", None)
    with pytest.raises(RuntimeError, match="AGENTFLOW_AUTH_STATIC_AUDIENCES"):
        settings_module._validate_production_security_config()


# --- static-key issuer ------------------------------------------------------------------------------------------------


def _static(**values) -> dict:
    """A complete HS256 configuration; ``None`` removes a variable and key values become ``SecretStr``."""
    fields = {
        "AGENTFLOW_AUTH_STATIC_ISSUER": "https://backend.example.test",
        "AGENTFLOW_AUTH_STATIC_AUDIENCES": '["agentflow"]',
        "AGENTFLOW_AUTH_STATIC_ALGORITHM": "HS256",
        "AGENTFLOW_AUTH_STATIC_SECRET": STATIC_SECRET,
        **{f"AGENTFLOW_AUTH_STATIC_{name}": value for name, value in values.items()},
    }
    return {
        name: SecretStr(value) if value is not None and name.endswith(("_SECRET", "_KEY")) else value
        for name, value in fields.items()
    }


def _static_issuer(**values) -> StaticKeyIssuer | None:
    return static_key_issuer(_configuration(**_static(**values)))


def test_a_complete_static_key_issuer_parses_with_provider_jwt_and_its_keys_in_rotation_order():
    static = _static_issuer(PREVIOUS_SECRET="previous-" + STATIC_SECRET)

    assert static is not None
    assert (static.issuer, static.audiences, static.provider, static.algorithm) == (
        "https://backend.example.test",
        ("agentflow",),
        "jwt",
        "HS256",
    )
    assert [(key.setting, key.value.get_secret_value()) for key in static.keys] == [
        ("AGENTFLOW_AUTH_STATIC_SECRET", STATIC_SECRET),
        ("AGENTFLOW_AUTH_STATIC_PREVIOUS_SECRET", "previous-" + STATIC_SECRET),
    ]
    assert STATIC_SECRET not in repr(static)


@pytest.mark.parametrize(
    "values, missing",
    [
        ({"ISSUER": None}, "AGENTFLOW_AUTH_STATIC_ISSUER"),
        ({"AUDIENCES": None}, "AGENTFLOW_AUTH_STATIC_AUDIENCES"),
        ({"ALGORITHM": None}, "AGENTFLOW_AUTH_STATIC_ALGORITHM"),
        ({"SECRET": None}, "AGENTFLOW_AUTH_STATIC_SECRET or AGENTFLOW_AUTH_STATIC_PUBLIC_KEY"),
        (
            {"SECRET": None, "PREVIOUS_SECRET": STATIC_SECRET},
            "AGENTFLOW_AUTH_STATIC_SECRET or AGENTFLOW_AUTH_STATIC_PUBLIC_KEY",
        ),
        (
            {"ISSUER": None, "AUDIENCES": None, "ALGORITHM": None, "SECRET": None, "PROVIDER": "jwt"},
            "AGENTFLOW_AUTH_STATIC_ISSUER, AGENTFLOW_AUTH_STATIC_AUDIENCES, AGENTFLOW_AUTH_STATIC_ALGORITHM, "
            "AGENTFLOW_AUTH_STATIC_SECRET or AGENTFLOW_AUTH_STATIC_PUBLIC_KEY",
        ),
    ],
    ids=["issuer", "audiences", "algorithm", "key", "previous-key-only", "provider-only"],
)
def test_a_partial_static_key_configuration_fails_naming_what_is_missing(values, missing):
    with pytest.raises(RuntimeError) as error:
        _static_issuer(**values)

    assert f"also set {missing}, or remove" in str(error.value)


def test_a_partial_static_key_environment_stops_the_process_without_printing_the_secret():
    result = _import_settings(AGENTFLOW_AUTH_STATIC_SECRET=STATIC_SECRET)

    assert result.returncode != 0
    assert "AGENTFLOW_AUTH_STATIC_* is incomplete" in result.stderr
    assert STATIC_SECRET not in result.stderr + result.stdout


@pytest.mark.protected_behavior("static-key-algorithm-must-match-the-key-kind")
@pytest.mark.parametrize(
    "values, named",
    [
        ({"PUBLIC_KEY": "pem"}, ("AGENTFLOW_AUTH_STATIC_SECRET", "AGENTFLOW_AUTH_STATIC_PUBLIC_KEY", "not both")),
        ({"SECRET": None, "PUBLIC_KEY": "pem"}, ("HS256", "AGENTFLOW_AUTH_STATIC_PUBLIC_KEY")),
        ({"ALGORITHM": "RS256"}, ("RS256", "AGENTFLOW_AUTH_STATIC_SECRET")),
        ({"PREVIOUS_PUBLIC_KEY": "pem"}, ("HS256", "AGENTFLOW_AUTH_STATIC_PREVIOUS_PUBLIC_KEY")),
        (
            {"ALGORITHM": "ES256", "SECRET": None, "PUBLIC_KEY": "pem", "PREVIOUS_SECRET": STATIC_SECRET},
            ("ES256", "AGENTFLOW_AUTH_STATIC_PREVIOUS_SECRET"),
        ),
        ({"ALGORITHM": "none"}, ("AGENTFLOW_AUTH_STATIC_ALGORITHM must be one of",)),
        ({"ALGORITHM": "hs256"}, ("AGENTFLOW_AUTH_STATIC_ALGORITHM must be one of",)),
        ({"ALGORITHM": "HS256,RS256"}, ("AGENTFLOW_AUTH_STATIC_ALGORITHM must be one of",)),
    ],
    ids=[
        "both-keys",
        "hmac-with-public-key",
        "rsa-with-secret",
        "hmac-with-previous-public-key",
        "ec-with-previous-secret",
        "none",
        "lowercase",
        "two-algorithms",
    ],
)
def test_a_static_key_that_does_not_match_its_algorithm_is_refused(values, named):
    with pytest.raises(RuntimeError) as error:
        _static_issuer(**values)

    assert all(name in str(error.value) for name in named)


@pytest.mark.protected_behavior("static-key-weak-secret-is-refused")
@pytest.mark.parametrize("setting", ["SECRET", "PREVIOUS_SECRET"])
@pytest.mark.parametrize(
    "secret",
    ["", STATIC_SECRET[:-1], f"{STATIC_SECRET}\n", f"{STATIC_SECRET}\udcff"],
    ids=["empty", "31-bytes", "padded", "not-utf-8"],
)
def test_a_weak_or_padded_static_secret_is_refused_without_printing_it(setting, secret):
    with pytest.raises(RuntimeError, match=f"AGENTFLOW_AUTH_STATIC_{setting} must") as error:
        _static_issuer(**{setting: secret})

    assert STATIC_SECRET[:-1] not in str(error.value)


@pytest.mark.parametrize("provider", ["auth0", "agentflow", "slack", "JWT", ""])
def test_a_reserved_or_malformed_static_provider_label_is_refused(provider):
    with pytest.raises(RuntimeError, match="AGENTFLOW_AUTH_STATIC_PROVIDER"):
        _static_issuer(PROVIDER=provider)


@pytest.mark.parametrize(
    "setting, value",
    [
        ("AUDIENCES", "agentflow"),
        ("AUDIENCES", "[]"),
        ("AUDIENCES", '"agentflow"'),
        ("AUDIENCES", '["agentflow", 1]'),
        ("AUDIENCES", '["agentflow", "agentflow"]'),
        ("AUDIENCES", '[""]'),
        ("ISSUER", ""),
        ("ISSUER", " https://backend.example.test"),
        ("ISSUER", "/"),
    ],
)
def test_a_malformed_static_issuer_or_audience_list_fails_naming_the_variable(setting, value):
    with pytest.raises(RuntimeError, match=f"AGENTFLOW_AUTH_STATIC_{setting}"):
        _static_issuer(**{setting: value})


@pytest.mark.protected_behavior("static-key-issuer-belongs-to-no-other-verifier")
@pytest.mark.parametrize(
    "other_setting, value",
    [
        (USER_ISSUERS_SETTING, json.dumps([_entry()])),
        (M2M_ISSUERS_SETTING, json.dumps([_entry()])),
        ("AUTH0_USER_TRUSTED_ISSUER_AUDIENCES", f"{ISSUER}|agentflow-api"),
        ("AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES", f"{ISSUER}|agentflow-api"),
        ("AUTH_SERVICE_ISSUER", ISSUER),
        ("AGENTFLOW_RUNTIME_SESSION_ISSUER", ISSUER),
        ("AGENT_MCP_PUBLIC_BASE_URL", ISSUER),
    ],
)
def test_a_static_issuer_that_any_other_verifier_owns_fails_naming_both(other_setting, value):
    configuration = _configuration(**_static(ISSUER=f"{ISSUER}/"), **{other_setting: value})

    with pytest.raises(RuntimeError) as error:
        _validate(configuration)

    assert "AGENTFLOW_AUTH_STATIC_ISSUER" in str(error.value)
    assert other_setting in str(error.value)


@pytest.mark.parametrize(
    "setting, mcp_issuer, deprecated_user_list, accepted",
    [
        ("AGENT_MCP_AUTH0_ISSUER", f"{ISSUER}/", False, True),
        ("AGENT_MCP_AUTH0_ISSUER", "https://other.example.test/", False, False),
        ("AGENT_MCP_AUTH0_ISSUER", "https://other.example.test/", True, True),
        ("AGENT_MCP_OIDC_ISSUER", f"{ISSUER}/", False, True),
        ("AGENT_MCP_OIDC_ISSUER", "https://other.example.test/", False, False),
        ("AGENT_MCP_OIDC_ISSUER", "https://other.example.test/", True, False),
    ],
)
def test_the_agent_mcp_login_issuer_may_be_the_static_issuer_but_not_an_untrusted_one(
    setting, mcp_issuer, deprecated_user_list, accepted
):
    deprecated = {"AUTH0_USER_TRUSTED_ISSUER_AUDIENCES": "https://legacy.example.test/|api"}
    configuration = _configuration(
        **_static(ISSUER=ISSUER),
        AGENT_MCP_SERVER_ENABLED=True,
        **{setting: mcp_issuer},
        **(deprecated if deprecated_user_list else {}),
    )

    if accepted:
        assert _validate(configuration) == ()
    else:
        with pytest.raises(RuntimeError, match=f"{setting}.*AGENTFLOW_AUTH_STATIC_ISSUER"):
            _validate(configuration)


def test_the_built_in_runtime_session_issuer_cannot_be_the_static_issuer():
    with pytest.raises(RuntimeError, match="built-in agentflow-runtime"):
        _validate(_configuration(**_static(ISSUER="agentflow-runtime")))


def test_a_static_issuer_works_next_to_other_issuers():
    configuration = _configuration(**_static(), AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS=json.dumps([_entry()]))

    assert _validate(configuration) == ()


@pytest.mark.protected_behavior("static-key-conflicts-with-a-custom-admin-provider")
def test_a_static_key_issuer_and_a_custom_admin_provider_fail_naming_both():
    with pytest.raises(RuntimeError) as error:
        _validate(_configuration(**_static(), AGENTFLOW_ADMIN_AUTH_PROVIDER="acme-sso"))

    assert "AGENTFLOW_AUTH_STATIC_*" in str(error.value)
    assert "AGENTFLOW_ADMIN_AUTH_PROVIDER" in str(error.value)
    assert "acme-sso" not in str(error.value)
