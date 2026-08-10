from __future__ import annotations

from typing import Any, cast

import pytest

from framework.integrations.manifests import (
    EXTERNAL_API_KEY_PROVIDERS,
    INTEGRATION_MANIFESTS,
    INTEGRATION_SPECS,
    IntegrationAgentBinding,
    IntegrationField,
    IntegrationManifest,
    IntegrationProbeBinding,
    IntegrationToolBinding,
    get_integration_manifest,
    integration_key_ids_for_provider,
    integration_location_for_key_id,
    is_external_api_key_integration,
    key_id_for_field,
    register_integration_manifest,
    register_integration_manifest_bindings,
    validate_integration_manifest_agent_bindings,
)
from framework.services import tenant_external_api_key_service as external_key_service

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _valid_field() -> IntegrationField:
    return IntegrationField(
        field_id="api_key",
        key_id="example",
        display_name="Example",
        env_vars=("EXAMPLE_API_KEY",),
        description="Example API key.",
    )


def test_manifest_registry_preserves_existing_api_key_integration_ids() -> None:
    assert set(INTEGRATION_MANIFESTS) == {
        "perplexity",
        "newsapi",
        "x_bearer_token",
        "reddit",
        "theirstack",
        "technologychecker",
        "opencorporates",
        "openweather",
        "youtube",
        "snowflake",
        "slack_agent",
        "alpaca",
    }
    assert INTEGRATION_SPECS is INTEGRATION_MANIFESTS
    assert external_key_service.INTEGRATION_SPECS is INTEGRATION_MANIFESTS


def test_manifest_registry_derives_legacy_external_key_provider_catalog() -> None:
    expected_key_ids = {
        "perplexity",
        "newsapi",
        "x_bearer_token",
        "reddit_client_id",
        "reddit_client_secret",
        "reddit_user_agent",
        "theirstack",
        "technologychecker",
        "opencorporates",
        "openweather",
        "youtube",
        "alpaca_api_key_id",
        "alpaca_secret_key",
    }
    assert set(EXTERNAL_API_KEY_PROVIDERS) == expected_key_ids
    assert "snowflake" not in EXTERNAL_API_KEY_PROVIDERS
    assert "slack_agent" not in EXTERNAL_API_KEY_PROVIDERS
    assert external_key_service.EXTERNAL_API_KEY_PROVIDERS is EXTERNAL_API_KEY_PROVIDERS

    for manifest in INTEGRATION_MANIFESTS.values():
        if not manifest.uses_external_api_keys:
            continue
        for field in manifest.fields:
            provider = EXTERNAL_API_KEY_PROVIDERS[field.key_id]
            assert provider.id == field.key_id
            assert provider.display_name == field.display_name
            assert provider.env_vars == field.env_vars
            assert provider.category == manifest.category
            assert provider.description == field.description


def test_manifest_fields_are_strict_and_complete() -> None:
    seen_key_ids: set[str] = set()
    for provider_id, manifest in INTEGRATION_MANIFESTS.items():
        assert manifest.provider_id == provider_id
        assert manifest.integration_id == provider_id
        assert manifest.docs_url is not None
        assert manifest.docs_url.startswith("https://")
        assert manifest.capabilities
        if manifest.uses_external_api_keys:
            assert manifest.probe is not None
            assert manifest.probe.probe_id == provider_id
            assert manifest.tool_bindings == ()
            assert is_external_api_key_integration(provider_id) is True

        field_ids = [field.field_id for field in manifest.fields]
        assert len(field_ids) == len(set(field_ids))
        for field in manifest.fields:
            assert field.platform_env_vars == field.env_vars
            assert field.env_vars
            assert field.key_id not in seen_key_ids
            assert integration_location_for_key_id(field.key_id) == (provider_id, field.field_id)
            assert key_id_for_field(provider_id, field.field_id) == field.key_id
            seen_key_ids.add(field.key_id)

    reddit_fields = {field.field_id: field for field in INTEGRATION_MANIFESTS["reddit"].fields}
    assert reddit_fields["client_id"].required is True
    assert reddit_fields["client_secret"].secret is True
    assert reddit_fields["user_agent"].required is False
    assert reddit_fields["user_agent"].secret is False
    assert reddit_fields["user_agent"].default == "AccountResearch/1.0"


def test_snowflake_manifest_is_managed_and_not_external_key_backed() -> None:
    manifest = INTEGRATION_MANIFESTS["snowflake"]

    assert manifest.auth_scheme == "key_pair"
    assert manifest.credential_mode == "managed_key_pair"
    assert manifest.uses_external_api_keys is False
    assert is_external_api_key_integration("snowflake") is False
    assert manifest.fields == ()
    assert manifest.probe is None
    assert integration_key_ids_for_provider("snowflake") == ()
    assert "warehouse_analytics" in manifest.capabilities
    assert manifest.agent_bindings_to_dicts() == [
        {
            "agent_name": "SnowflakeAgent",
            "binding_type": "sub_agent",
            "parent_agent_name": "MainAgent",
        }
    ]
    assert manifest.tool_bindings_to_dicts() == [
        {"tool_name": "list_schemas", "agent_name": "SnowflakeAgent", "capability": "schema_discovery"},
        {"tool_name": "search_tables", "agent_name": "SnowflakeAgent", "capability": "schema_discovery"},
        {"tool_name": "describe_table", "agent_name": "SnowflakeAgent", "capability": "schema_inspection"},
        {"tool_name": "validate_sql", "agent_name": "SnowflakeAgent", "capability": "sql_validation"},
        {"tool_name": "execute_sql", "agent_name": "SnowflakeAgent", "capability": "read_only_sql_execution"},
    ]


def test_slack_manifest_is_managed_oauth_and_not_external_key_backed() -> None:
    manifest = INTEGRATION_MANIFESTS["slack_agent"]

    assert manifest.display_name == "Slack"
    assert manifest.auth_scheme == "oauth_authorization_code"
    assert manifest.credential_mode == "managed_oauth_installation"
    assert manifest.uses_external_api_keys is False
    assert is_external_api_key_integration("slack_agent") is False
    assert manifest.fields == ()
    assert manifest.probe is None
    assert integration_key_ids_for_provider("slack_agent") == ()
    assert set(manifest.capabilities) == {
        "channels_read",
        "users_read",
        "message_history",
        "message_search",
        "message_send",
        "reactions_write",
    }
    assert manifest.agent_bindings_to_dicts() == [
        {
            "agent_name": "SlackAgent",
            "binding_type": "sub_agent",
            "parent_agent_name": "MainAgent",
        }
    ]
    assert manifest.tool_bindings_to_dicts() == [
        {"tool_name": "list_slack_channels", "agent_name": "SlackAgent", "capability": "channels_read"},
        {"tool_name": "find_slack_users", "agent_name": "SlackAgent", "capability": "users_read"},
        {"tool_name": "get_slack_channel_history", "agent_name": "SlackAgent", "capability": "message_history"},
        {"tool_name": "get_slack_thread_replies", "agent_name": "SlackAgent", "capability": "message_history"},
        {"tool_name": "post_meeting_notes_to_slack", "agent_name": "MainAgent", "capability": "message_send"},
        {"tool_name": "send_slack_message", "agent_name": "MainAgent", "capability": "message_send"},
        {"tool_name": "add_slack_reaction", "agent_name": "MainAgent", "capability": "reactions_write"},
        {"tool_name": "send_slack_dm", "agent_name": "MainAgent", "capability": "message_send"},
        {"tool_name": "search_slack_messages", "agent_name": "SlackAgent", "capability": "message_search"},
    ]


def test_manifest_lookup_rejects_aliases_and_coercion() -> None:
    assert get_integration_manifest("perplexity").provider_id == "perplexity"

    for invalid_provider_id in ("PERPLEXITY", "perplexity_api_key", " technologychecker ", "technology-checker"):
        with pytest.raises(ValueError, match="Unknown integration provider id"):
            get_integration_manifest(invalid_provider_id)


def test_integration_key_ids_for_provider_returns_manifest_key_ids() -> None:
    assert integration_key_ids_for_provider("perplexity") == ("perplexity",)
    assert integration_key_ids_for_provider("youtube") == ("youtube",)
    assert integration_key_ids_for_provider("snowflake") == ()
    assert integration_key_ids_for_provider("reddit") == (
        "reddit_client_id",
        "reddit_client_secret",
        "reddit_user_agent",
    )


def test_integration_key_ids_for_provider_rejects_unknown_provider_and_aliases() -> None:
    for invalid_provider_id in ("not_an_integration", "perplexity_api_key", " technologychecker "):
        with pytest.raises(ValueError, match="Unknown integration provider id"):
            integration_key_ids_for_provider(invalid_provider_id)


def test_manifest_dataclasses_reject_malformed_field_definitions() -> None:
    with pytest.raises(ValueError, match="field_id"):
        IntegrationField(
            field_id="api-key",
            key_id="example",
            display_name="Example",
            env_vars=("EXAMPLE_API_KEY",),
            description="Example API key.",
        )

    with pytest.raises(ValueError, match="env_vars"):
        IntegrationField(
            field_id="api_key",
            key_id="example",
            display_name="Example",
            env_vars=cast(Any, ["EXAMPLE_API_KEY"]),
            description="Example API key.",
        )


def test_manifest_dataclasses_reject_malformed_manifest_definitions() -> None:
    field = _valid_field()

    with pytest.raises(ValueError, match="provider_id"):
        IntegrationManifest(
            provider_id="Example",
            display_name="Example",
            category="example",
            description="Example integration.",
            auth_scheme="api_key",
            fields=(field,),
            docs_url="https://example.com/docs",
            probe=IntegrationProbeBinding("example"),
            capabilities=("example",),
        )

    with pytest.raises(ValueError, match="fields"):
        IntegrationManifest(
            provider_id="example",
            display_name="Example",
            category="example",
            description="Example integration.",
            auth_scheme="api_key",
            fields=cast(Any, [field]),
            docs_url="https://example.com/docs",
            probe=IntegrationProbeBinding("example"),
            capabilities=("example",),
        )

    with pytest.raises(ValueError, match="duplicate field ids"):
        IntegrationManifest(
            provider_id="example",
            display_name="Example",
            category="example",
            description="Example integration.",
            auth_scheme="api_key",
            fields=(field, field),
            docs_url="https://example.com/docs",
            probe=IntegrationProbeBinding("example"),
            capabilities=("example",),
        )

    with pytest.raises(ValueError, match="docs_url"):
        IntegrationManifest(
            provider_id="example",
            display_name="Example",
            category="example",
            description="Example integration.",
            auth_scheme="api_key",
            fields=(field,),
            docs_url="http://example.com/docs",
            probe=IntegrationProbeBinding("example"),
            capabilities=("example",),
        )

    with pytest.raises(ValueError, match="external_api_key manifests"):
        IntegrationManifest(
            provider_id="example",
            display_name="Example",
            category="example",
            description="Example integration.",
            auth_scheme="api_key",
            fields=(),
            docs_url="https://example.com/docs",
            probe=IntegrationProbeBinding("example"),
            capabilities=("example",),
        )

    with pytest.raises(ValueError, match="tool_name"):
        IntegrationToolBinding(tool_name="ListSchemas", agent_name="SnowflakeAgent")

    with pytest.raises(ValueError, match="binding_type"):
        IntegrationAgentBinding(
            agent_name="SnowflakeAgent",
            binding_type=cast(Any, "tool"),
        )


def test_manifest_agent_bindings_reference_registered_agents() -> None:
    from agents import register_agent_implementations
    from framework.agents.agent_factory import AgentFactory

    original_implementations = AgentFactory.list_implementations()
    try:
        AgentFactory.clear_registrations()
        register_agent_implementations()

        validate_integration_manifest_agent_bindings(AgentFactory.list_implementations().keys())
    finally:
        AgentFactory.clear_registrations()
        for name, implementation in original_implementations.items():
            AgentFactory.register_implementation(name, implementation)


def test_manifest_agent_binding_validation_rejects_unknown_agent_references() -> None:
    manifest = IntegrationManifest(
        provider_id="example",
        display_name="Example",
        category="example",
        description="Example managed integration.",
        auth_scheme="key_pair",
        credential_mode="managed_key_pair",
        fields=(),
        docs_url="https://example.com/docs",
        probe=None,
        capabilities=("example",),
        agent_bindings=(
            IntegrationAgentBinding(
                agent_name="MissingAgent",
                binding_type="sub_agent",
                parent_agent_name="MainAgent",
            ),
        ),
    )

    with pytest.raises(ValueError, match="unknown agent_name 'MissingAgent'"):
        validate_integration_manifest_agent_bindings(
            {"MainAgent", "SnowflakeAgent"},
            manifests={"example": manifest},
        )


def test_manifest_tool_binding_validation_rejects_unknown_agent_references() -> None:
    manifest = IntegrationManifest(
        provider_id="example",
        display_name="Example",
        category="example",
        description="Example managed integration.",
        auth_scheme="key_pair",
        credential_mode="managed_key_pair",
        fields=(),
        docs_url="https://example.com/docs",
        probe=None,
        capabilities=("example",),
        tool_bindings=(
            IntegrationToolBinding(
                tool_name="example_tool",
                agent_name="MissingAgent",
                capability="example",
            ),
        ),
    )

    with pytest.raises(ValueError, match="unknown tool_bindings.agent_name 'MissingAgent'"):
        validate_integration_manifest_agent_bindings(
            {"MainAgent", "SnowflakeAgent"},
            manifests={"example": manifest},
        )


def test_customer_manifest_registration_updates_external_key_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    import framework.integrations.manifests as manifests_module

    monkeypatch.setattr(manifests_module, "INTEGRATION_MANIFESTS", dict(manifests_module.INTEGRATION_MANIFESTS))
    monkeypatch.setattr(
        manifests_module,
        "EXTERNAL_API_KEY_PROVIDERS",
        dict(manifests_module.EXTERNAL_API_KEY_PROVIDERS),
    )
    monkeypatch.setattr(manifests_module, "_KEY_ID_TO_LOCATION", dict(manifests_module._KEY_ID_TO_LOCATION))
    manifest = IntegrationManifest(
        provider_id="customer_crm",
        display_name="Customer CRM",
        category="crm",
        description="Customer-owned CRM integration.",
        auth_scheme="api_key",
        fields=(
            IntegrationField(
                field_id="api_key",
                key_id="customer_crm_api_key",
                display_name="API key",
                env_vars=("CUSTOMER_CRM_API_KEY",),
                description="Customer CRM API key.",
            ),
        ),
        docs_url="https://example.com/docs",
        probe=IntegrationProbeBinding(probe_id="customer_crm"),
        capabilities=("records",),
    )

    register_integration_manifest(manifest)

    assert manifests_module.INTEGRATION_MANIFESTS["customer_crm"] is manifest
    assert manifests_module.EXTERNAL_API_KEY_PROVIDERS["customer_crm_api_key"].env_vars == ("CUSTOMER_CRM_API_KEY",)
    assert manifests_module._KEY_ID_TO_LOCATION["customer_crm_api_key"] == ("customer_crm", "api_key")

    with pytest.raises(ValueError, match="already registered"):
        register_integration_manifest(manifest)


def test_extension_can_augment_existing_manifest_bindings(monkeypatch: pytest.MonkeyPatch) -> None:
    import framework.integrations.manifests as manifests_module

    monkeypatch.setattr(manifests_module, "INTEGRATION_MANIFESTS", dict(manifests_module.INTEGRATION_MANIFESTS))

    register_integration_manifest_bindings(
        "slack_agent",
        tool_bindings=(
            IntegrationToolBinding(
                tool_name="customer_slack_search",
                agent_name="SlackAgent",
                capability="message_search",
            ),
        ),
    )

    manifest = manifests_module.INTEGRATION_MANIFESTS["slack_agent"]
    assert manifest.tool_bindings[-1].tool_name == "customer_slack_search"


def test_manifest_binding_augmentation_rejects_duplicates_and_unknown_manifests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import framework.integrations.manifests as manifests_module

    monkeypatch.setattr(manifests_module, "INTEGRATION_MANIFESTS", dict(manifests_module.INTEGRATION_MANIFESTS))
    existing = manifests_module.INTEGRATION_MANIFESTS["slack_agent"].tool_bindings[0]

    with pytest.raises(ValueError, match="duplicate tool bindings"):
        register_integration_manifest_bindings("slack_agent", tool_bindings=(existing,))
    with pytest.raises(ValueError, match="unregistered integration manifest"):
        register_integration_manifest_bindings(
            "missing_provider",
            tool_bindings=(IntegrationToolBinding(tool_name="missing_tool"),),
        )
