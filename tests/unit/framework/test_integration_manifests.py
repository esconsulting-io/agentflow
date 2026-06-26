from __future__ import annotations

from typing import Any, cast

import pytest

from framework.integrations.manifests import (
    EXTERNAL_API_KEY_PROVIDERS,
    INTEGRATION_MANIFESTS,
    INTEGRATION_SPECS,
    IntegrationField,
    IntegrationManifest,
    IntegrationProbeBinding,
    get_integration_manifest,
    integration_key_ids_for_provider,
    integration_location_for_key_id,
    key_id_for_field,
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
    }
    assert set(EXTERNAL_API_KEY_PROVIDERS) == expected_key_ids
    assert external_key_service.EXTERNAL_API_KEY_PROVIDERS is EXTERNAL_API_KEY_PROVIDERS

    for manifest in INTEGRATION_MANIFESTS.values():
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
        assert manifest.probe is not None
        assert manifest.probe.probe_id == provider_id
        assert manifest.capabilities
        assert manifest.tool_bindings == ()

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


def test_manifest_lookup_rejects_aliases_and_coercion() -> None:
    assert get_integration_manifest("perplexity").provider_id == "perplexity"

    for invalid_provider_id in ("PERPLEXITY", "perplexity_api_key", " technologychecker ", "technology-checker"):
        with pytest.raises(ValueError, match="Unknown integration provider id"):
            get_integration_manifest(invalid_provider_id)


def test_integration_key_ids_for_provider_returns_manifest_key_ids() -> None:
    assert integration_key_ids_for_provider("perplexity") == ("perplexity",)
    assert integration_key_ids_for_provider("youtube") == ("youtube",)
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
