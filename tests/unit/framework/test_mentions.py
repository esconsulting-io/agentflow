from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import get_args
from uuid import UUID

from fastapi import Request
from fastapi.routing import APIRoute
import pytest

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.authorization import POLICY_MARKER, declared_policies
from agentflow_core.app.endpoints import mention_types as mention_types_endpoint
from agentflow_core.app.endpoints.mention_types import (
    MentionDataObjectPreviewRequest,
    MentionTypeCreateRequest,
    MentionTypeUpdateRequest,
    _guard_editable_definition,
    _validate_definition_payload,
    list_mention_data_objects,
    preview_mention_data_object,
)
from agentflow_core.extensions.api import mentions as mention_api
from agentflow_core.mention_resolvers.dynamic_mentions import resolve_dynamic_mention_entities
from agentflow_core.mentions import defaults as mention_defaults
from agentflow_core.mentions.catalog import (
    find_mention_type_by_id,
    get_mention_type,
    get_mention_type_by_id,
    list_mention_types,
)
from agentflow_core.mentions.defaults import get_builtin_mention_definitions
from agentflow_core.mentions.models import (
    MENTION_TRIGGER_OPTIONS,
    DataObjectMentionConfig,
    MentionDataObject,
    MentionDefinition,
    MentionHydrationResult,
    MentionOptionHover,
    MentionOptionHoverField,
    MentionTrigger,
)
from agentflow_core.mentions.providers import (
    MentionProviderError,
    MentionSearchProvider,
    get_data_object_catalog_provider,
    get_provider,
    hydrate_mention_context,
    restore_mention_providers,
    search_mentions,
    snapshot_mention_providers,
)
from tests.fixtures.principals import authenticated_principal_fixture
from tests.utils.principal_fakes import human_principal
from tests.utils.real_data_factory import RealTestDataFactory


def _policy_gates(dependant):
    """Every registry policy gate in a route's dependant tree, outermost first."""
    gates = [dependant.call] if getattr(dependant.call, POLICY_MARKER, None) is not None else []
    for child in dependant.dependencies:
        gates.extend(_policy_gates(child))
    return gates


@pytest.fixture
def isolated_mention_providers():
    """Restore the mention provider registry after a test registers or replaces providers."""
    registry_before = snapshot_mention_providers()
    yield
    restore_mention_providers(registry_before)


@pytest.mark.usefixtures("isolated_mention_providers")
async def test_mention_registration_restores_live_availability_with_provider(monkeypatch):
    from agentflow_core.mentions import providers
    from agentflow_core.provider_catalog.availability_types import IntegrationAvailability

    class SearchProvider(MentionSearchProvider):
        key = "tenant_search"
        label = "Search"
        integration_id = "perplexity"

    calls = []

    async def availability(integration_id):
        calls.append(integration_id)
        connected = len(calls) > 1
        return IntegrationAvailability(integration_id, connected, "fixture", "unknown", reason="Connect search")

    monkeypatch.setattr(mention_api, "get_integration_availability", availability)
    provider = SearchProvider()
    mention_api.register_mention_provider(provider)
    snapshot = snapshot_mention_providers()
    restore_mention_providers({})
    assert not providers.is_mention_provider_registered(provider.key)
    restore_mention_providers(snapshot)
    assert get_provider(provider.key) is provider
    assert calls == []
    with pytest.raises(providers.MentionSourceUnavailableError, match="Connect search"):
        await providers.require_mention_provider_available(provider)
    assert await providers.connected_mention_providers([provider.key, provider.key]) == {provider.key}
    assert calls == ["perplexity", "perplexity"]


@pytest.mark.usefixtures("isolated_mention_providers")
async def test_mention_provider_completion_preserves_the_concrete_adapter_on_conflicting_registration():
    from agentflow_core.mentions import providers
    from agentflow_core.mentions.models import MentionOption

    class FixtureProvider(MentionSearchProvider):
        key = "fixture_registry"
        label = "Fixture source"
        description = "Locally bound fixture source."

        def __init__(self, entity_name):
            self.entity_name = entity_name

        async def search(self, definition, *, query, limit=10, context=None):
            return [MentionOption(id="owned-record", name=self.entity_name)]

        async def hydrate(self, definition, *, ref_id, ref=None):
            return MentionHydrationResult(id=ref_id, name=self.entity_name)

    key = "fixture_registry"
    providers.register_placeholder_mention_provider(key, "Pending adapter", "Declared by this extension.")
    providers.register_placeholder_mention_provider(key, "Pending adapter", "Declared by this extension.")
    assert providers.get_provider(key).generic_hydration_available is False
    concrete = FixtureProvider("Original source")
    providers.register_mention_provider(concrete)
    providers.register_mention_provider(concrete)
    with pytest.raises(ValueError, match="already has a concrete registered adapter"):
        providers.register_placeholder_mention_provider(key, "Pending adapter", "Declared by this extension.")
    conflicting = FixtureProvider("Unintended replacement")
    with pytest.raises(ValueError, match="already has a concrete registered adapter"):
        providers.register_mention_provider(conflicting)
    definition = mention_defaults.system_mention_definition(
        key=key, label="Fixture", trigger="@", provider_key=key, system="fixture", icon="keyword-tag"
    )
    [option] = await providers.get_provider(key).search(definition, query="owned-record")
    assert (option.id, option.name) == ("owned-record", "Original source")
    hydrated = await providers.get_provider(key).hydrate(definition, ref_id=option.id)
    assert hydrated == MentionHydrationResult(id="owned-record", name="Original source")


def test_extension_mention_collision_rolls_back_partial_definitions_and_providers(monkeypatch, tmp_path):
    from agentflow_core.content_sources import ContentCollisionError
    from agentflow_core.mentions import providers

    prefix = """from agentflow_core.mentions.defaults import register_mention_definitions, system_mention_definition
def entry(key, label):
    return system_mention_definition(key=key, label=label, trigger="@", provider_key="static",
                                     system="fixture", icon="keyword-tag")
"""
    first, second = (tmp_path / name for name in ("first", "second"))
    first.mkdir()
    second.mkdir()
    (first / "MENTIONS.py").write_text(
        prefix
        + """register_mention_definitions(
    [entry("collision_mention", "First")], layer="fixture", source=__file__)
""",
        encoding="utf-8",
    )
    (second / "MENTIONS.py").write_text(
        prefix
        + """from agentflow_core.mentions.providers import register_placeholder_mention_provider
register_placeholder_mention_provider("partial_provider", "Partial provider", "Fixture")
register_mention_definitions([entry("partial_mention", "Partial"), entry("collision_mention", "Second")],
                             layer="fixture", source=__file__)
""",
        encoding="utf-8",
    )
    try:
        with monkeypatch.context() as scoped:
            scoped.setattr(mention_defaults, "_DEFINITIONS", {})
            scoped.setattr(mention_defaults, "_DEFINITION_SOURCES", {})
            scoped.setattr(providers, "_PROVIDERS", dict(providers._PROVIDERS))
            result = mention_defaults.MentionDiscoveryResult()
            mention_defaults._scan_mention_root(first, result, layer="extension")
            mention_defaults._scan_mention_root(first, result, layer="extension")
            with pytest.raises(ContentCollisionError, match="Duplicate extension mention 'collision_mention'"):
                mention_defaults._scan_mention_root(second, result, layer="extension")
            assert {key: definition.label for key, definition in mention_defaults._DEFINITIONS.items()} == {
                "collision_mention": "First"
            }
            assert not providers.is_mention_provider_registered("partial_provider")
            existing = mention_defaults._DEFINITIONS["collision_mention"]
            assert "_content_source" not in existing.model_dump()
            # The failed import must not leave extension provenance bound to a later built-in declaration.
            assert (
                mention_defaults.register_mention_definition(existing.model_copy(update={"label": "Built-in"})) is False
            )
            corrected = (
                (second / "MENTIONS.py")
                .read_text()
                .replace('entry("collision_mention", "Second")', 'entry("renamed_mention", "Second")')
            )
            (second / "MENTIONS.py").write_text(corrected, encoding="utf-8")
            mention_defaults._scan_mention_root(second, result, layer="extension")
            assert {key: definition.label for key, definition in mention_defaults._DEFINITIONS.items()} == {
                "collision_mention": "First",
                "partial_mention": "Partial",
                "renamed_mention": "Second",
            }
            assert providers.is_mention_provider_registered("partial_provider")
    finally:
        import sys

        for root in (first, second):
            sys.modules.pop(mention_defaults._external_mention_module_name(root / "MENTIONS.py"), None)
        mention_defaults._refresh_caches()


def _fake_get_database():
    class _Db:
        async def list_db_mention_types(self, *, session=None):
            return []

        async def list_db_mention_type_availability(self, *, session=None):
            return {}

        async def get_db_mention_type_availability(self, _key):
            return None

        async def get_db_mention_type(self, **_kwargs):
            return None

    async def _get():
        return _Db()

    return _get


async def _noop_request_tool_context(*, current_user, credentials) -> None:
    _ = (current_user, credentials)


def _http_request() -> Request:
    return Request({"type": "http", "method": "POST", "path": "/", "headers": []})


class _MentionDb:
    async def get_db_mention_type_availability(self, mention_type_key: str):
        assert mention_type_key == "support_ticket"
        return None

    async def get_db_mention_type(self, *, id: str | None = None, key: str | None = None):
        if id is not None:
            raise AssertionError("key lookups should not be cast as UUID ids")
        if key != "support_ticket":
            return None
        return {
            "id": "9f07e681-ae50-4719-96bc-92ddc08723e8",
            "key": "support_ticket",
            "label": "Support ticket",
            "description": "Escalated support cases.",
            "trigger": "@",
            "icon": "task",
            "icon_color": "gray",
            "provider_key": "static",
            "source_config": {},
            "display_config": {},
            "drawer_config": {"kind": "record", "record_type": "support_ticket"},
            "hover_config": {},
            "enrichment_config": {},
            "created_by_user_id": "auth0|user",
            "created_at": None,
            "updated_at": None,
        }


class _DynamicMentionDb:
    def __init__(self):
        self.lookups: list[str] = []

    rows = {
        "9f07e681-ae50-4719-96bc-92ddc08723e8": {
            "id": "9f07e681-ae50-4719-96bc-92ddc08723e8",
            "key": "support_ticket",
            "label": "Support ticket",
            "description": "Escalated support cases.",
            "trigger": "@",
            "icon": "task",
            "icon_color": "gray",
            "provider_key": "static",
            "source_config": {
                "options": [
                    {"id": "TICK-1", "name": "Login broken", "status": "Escalated"},
                    {"id": "TICK-2", "name": "Export slow", "status": "Open"},
                ]
            },
            "display_config": {},
            "drawer_config": {"kind": "record", "record_type": "support_ticket"},
            "hover_config": {},
            "enrichment_config": {"template": "Ticket {id}: {name} ({status})"},
            "created_by_user_id": "auth0|user",
            "created_at": None,
            "updated_at": None,
        }
    }

    async def get_db_mention_type(self, *, id: str | None = None, key: str | None = None):
        if id is not None:
            self.lookups.append(id)
            return self.rows.get(id)
        if key is not None:
            self.lookups.append(key)
            return next((row for row in self.rows.values() if row["key"] == key), None)
        return None

    async def get_db_mention_type_availability(self, mention_type_key: str):
        assert mention_type_key == "support_ticket"
        return None


class _ListMentionDb:
    def __init__(self, availability: dict[str, bool] | None = None):
        self.availability = availability or {}

    async def list_db_mention_type_availability(self, *, session=None):
        return self.availability

    async def list_db_mention_types(self, *, session=None):
        return [
            {
                "id": "9f07e681-ae50-4719-96bc-92ddc08723e8",
                "key": "support_ticket",
                "label": "Support ticket",
                "description": "Escalated support cases.",
                "trigger": "@",
                "icon": "task",
                "icon_color": "gray",
                "provider_key": "static",
                "source_config": {},
                "display_config": {},
                "drawer_config": {"kind": "record", "record_type": "support_ticket"},
                "hover_config": {},
                "enrichment_config": {},
                "created_by_user_id": "auth0|user",
                "created_at": None,
                "updated_at": None,
            }
        ]


def test_mention_editor_options_return_backend_owned_trigger_catalog():
    response = mention_types_endpoint.get_mention_type_editor_options()

    assert response.model_dump(mode="json") == {
        "allowed_triggers": [
            {"value": "@", "label": "At mention", "description": "Mention records and people with @."},
            {"value": "#", "label": "Hash mention", "description": "Mention channels and grouped records with #."},
            {"value": "/", "label": "Slash mention", "description": "Mention files and knowledge sources with /."},
        ],
        "default_trigger": "@",
    }


def test_mention_trigger_options_match_domain_literal_exactly():
    assert tuple(option.value for option in MENTION_TRIGGER_OPTIONS) == get_args(MentionTrigger)


@pytest.mark.parametrize("request_type", [MentionTypeCreateRequest, MentionTypeUpdateRequest])
def test_mention_write_requests_reject_triggers_outside_editor_catalog(request_type):
    payload = {"trigger": "!"}
    if request_type is MentionTypeCreateRequest:
        payload.update({"name": "support_ticket", "label": "Support ticket"})

    with pytest.raises(ValueError, match="trigger"):
        request_type.model_validate(payload)


@pytest.mark.asyncio
async def test_custom_slash_mention_coexists_with_builtin_slash_mentions():
    class _SlashMentionDb(_ListMentionDb):
        async def list_db_mention_types(self, *, session=None):
            rows = await super().list_db_mention_types()
            return [{**row, "trigger": "/"} for row in rows]

    definitions = await list_mention_types(_SlashMentionDb(), include_unavailable=False)

    slash_keys = {definition.key for definition in definitions if definition.trigger == "/"}
    assert {"file", "knowledge_base", "support_ticket"} <= slash_keys


def test_data_object_config_bounds_and_orders_hover_fields():
    config = DataObjectMentionConfig.model_validate(
        {
            "schema_slug": "orders",
            "label_field": "order_number",
            "subtitle_fields": ["status"],
            "hover_fields": ["customer_name", "total", "status"],
            "search_fields": ["order_number"],
            "context_fields": ["notes"],
        }
    )

    assert config.hover_fields == ["customer_name", "total", "status"]
    with pytest.raises(ValueError, match="at most 6"):
        DataObjectMentionConfig.model_validate(
            {
                **config.model_dump(mode="python"),
                "hover_fields": [f"field_{index}" for index in range(7)],
            }
        )


@pytest.mark.asyncio
async def test_get_mention_type_supports_custom_key_lookup_without_uuid_cast():
    definition = await get_mention_type(_MentionDb(), "support_ticket")

    assert definition is not None
    assert definition.key == "support_ticket"
    assert definition.ref_config == {
        "system": "dynamic",
        "type": "support_ticket",
        "mention_type_id": "9f07e681-ae50-4719-96bc-92ddc08723e8",
    }


@pytest.mark.asyncio
async def test_get_mention_type_requires_exact_key_match():
    assert await get_mention_type(_MentionDb(), "Support_Ticket") is None
    assert await get_mention_type(_MentionDb(), " support_ticket ") is None


@pytest.mark.asyncio
async def test_get_mention_type_applies_tenant_availability_override():
    class _DisabledMentionDb(_MentionDb):
        async def get_db_mention_type_availability(self, mention_type_key: str):
            assert mention_type_key == "support_ticket"
            return False

    definition = await get_mention_type(_DisabledMentionDb(), "support_ticket")

    assert definition is not None
    assert definition.available is False


@pytest.mark.asyncio
async def test_get_mention_type_rejects_malformed_catalog_rows():
    class _MalformedMentionDb(_MentionDb):
        async def get_db_mention_type(self, *, id: str | None = None, key: str | None = None):
            row = await super().get_db_mention_type(id=id, key=key)
            return {**row, "source_config": []} if row else None

    with pytest.raises(ValueError, match="source_config"):
        await get_mention_type(_MalformedMentionDb(), "support_ticket")


@pytest.mark.asyncio
async def test_static_provider_search_and_hydration_escape_template_values():
    definition = MentionDefinition(
        id="9f07e681-ae50-4719-96bc-92ddc08723e8",
        key="support_ticket",
        label="Support ticket",
        provider_key="static",
        source_config={
            "options": [
                {
                    "id": "TICK-1",
                    "name": "Login shows {status}",
                    "subtitle": "Priority <high>",
                    "status": "Escalated <script>",
                }
            ]
        },
        enrichment_config={"template": "Ticket {id}: {name} is {status} {unknown}"},
    )

    options = await search_mentions(definition, query="login", limit=5)
    hydrated = await hydrate_mention_context(definition, ref_id="TICK-1")

    assert options[0]["id"] == "TICK-1"
    assert options[0]["subtitle"] == "Priority <high>"
    assert hydrated is not None
    assert hydrated["system"] == "dynamic"
    assert hydrated["type"] == "support_ticket"
    assert hydrated["content"] == "Ticket TICK-1: Login shows {status} is Escalated &lt;script&gt; {unknown}"

    # An option removed from the config resolves to nothing rather than echoing
    # back whatever the caller happened to pass in.
    assert await hydrate_mention_context(definition, ref_id="TICK-DELETED") is None


@pytest.mark.asyncio
async def test_provider_without_hydration_fails_instead_of_echoing_the_ref():
    """The base contract has no default: a provider that cannot look an id up must say so."""

    class _SearchOnlyProvider(MentionSearchProvider):
        key = "search_only"
        label = "Search only"
        description = "Has no hydrate implementation."

    definition = MentionDefinition(
        id="1b8b1c0e-4b0e-4f4e-9c5e-6a1f1d2b3c4d",
        key="search_only_mention",
        label="Search only",
        provider_key="search_only",
    )

    with pytest.raises(NotImplementedError):
        await _SearchOnlyProvider().hydrate(definition, ref_id="anything")


def test_edit_config_guard_rejects_system_and_non_configurable_mentions(monkeypatch):
    definition = MentionDefinition(
        id="tenant:legacy",
        key="legacy",
        label="Legacy",
        provider_key="legacy_provider",
        created_by_user_id="auth0|user",
    )

    monkeypatch.setattr(
        mention_types_endpoint,
        "get_provider",
        lambda _provider_key: SimpleNamespace(custom_config_available=False),
    )
    with pytest.raises(ApiError, match="cannot be edited from settings") as unsupported:
        _guard_editable_definition(definition)
    assert unsupported.value.status_code == 409

    with pytest.raises(ApiError, match="system mention type") as system:
        _guard_editable_definition(definition.model_copy(update={"is_system": True}))
    assert system.value.status_code == 409


def test_edit_config_guard_allows_user_created_configurable_mentions(monkeypatch):
    definition = MentionDefinition(
        id="tenant:custom",
        key="custom",
        label="Custom",
        provider_key="static",
        created_by_user_id="auth0|user",
    )
    monkeypatch.setattr(
        mention_types_endpoint,
        "get_provider",
        lambda _provider_key: SimpleNamespace(custom_config_available=True),
    )

    _guard_editable_definition(definition)


@pytest.mark.asyncio
async def test_http_provider_search_maps_configured_json_response(monkeypatch):
    from agentflow_core.mentions import http_provider

    async def fake_assert_url_fetch_allowed(url: str) -> str:
        assert url == "https://tickets.example/search?q=login%20%7Blimit%7D&limit=3"
        return url

    class _Response:
        status_code = 200

        def json(self):
            return {
                "items": [
                    {
                        "ticket": {"id": "TICK-1", "title": "Login broken"},
                        "status": "Escalated",
                        "owner": {"name": "Ada"},
                    }
                ]
            }

    class _Client:
        def __init__(self, *args, **kwargs):  # noqa: ARG002
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def request(self, method, url, **kwargs):
            assert method == "GET"
            assert url == "https://tickets.example/search?q=login%20%7Blimit%7D&limit=3"
            assert kwargs["headers"] == {"x-api-key": "test-key", "x-search": "login {limit}"}
            return _Response()

    monkeypatch.setattr(http_provider, "assert_url_fetch_allowed", fake_assert_url_fetch_allowed)
    monkeypatch.setattr(http_provider, "create_http_client", _Client)

    definition = MentionDefinition(
        id="9f07e681-ae50-4719-96bc-92ddc08723e8",
        key="support_ticket",
        label="Support ticket",
        provider_key="http",
        source_config={
            "search_url_template": "https://tickets.example/search?q={query_urlencoded}&limit={limit}",
            "headers": {"x-api-key": "test-key", "x-search": "{query}"},
            "results_path": "items",
            "id_path": "ticket.id",
            "name_path": "ticket.title",
            "subtitle_path": "status",
        },
    )

    options = await search_mentions(definition, query="login {limit}", limit=3)

    assert options[0]["id"] == "TICK-1"
    assert options[0]["name"] == "Login broken"
    assert options[0]["subtitle"] == "Escalated"
    assert options[0]["metadata"]["ref_system"] == "dynamic"


@pytest.mark.asyncio
async def test_http_provider_metadata_cannot_override_context_ref_contract(monkeypatch):
    from agentflow_core.mentions import http_provider

    async def fake_assert_url_fetch_allowed(url: str) -> str:
        return url

    class _Response:
        status_code = 200

        def json(self):
            return {
                "data": [
                    {
                        "id": "TICK-1",
                        "name": "Login broken",
                        "ref_system": "evil",
                        "ref_type": "wrong",
                        "mention_type_key": "wrong",
                    }
                ]
            }

    class _Client:
        def __init__(self, *args, **kwargs):  # noqa: ARG002
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def request(self, method, url, **kwargs):  # noqa: ARG002
            return _Response()

    monkeypatch.setattr(http_provider, "assert_url_fetch_allowed", fake_assert_url_fetch_allowed)
    monkeypatch.setattr(http_provider, "create_http_client", _Client)

    definition = MentionDefinition(
        id="9f07e681-ae50-4719-96bc-92ddc08723e8",
        key="support_ticket",
        label="Support ticket",
        provider_key="http",
        source_config={"search_url_template": "https://tickets.example/search"},
    )

    options = await search_mentions(definition, query="login", limit=3)

    assert options[0]["metadata"]["ref_system"] == "dynamic"
    assert options[0]["metadata"]["ref_type"] == "support_ticket"
    assert options[0]["metadata"]["mention_type_key"] == "support_ticket"


@pytest.mark.asyncio
async def test_http_provider_rejects_non_string_result_identity(monkeypatch):
    from agentflow_core.mentions import http_provider

    async def fake_assert_url_fetch_allowed(url: str) -> str:
        return url

    class _Response:
        status_code = 200

        def json(self):
            return {"data": [{"id": 123, "name": "Login broken"}]}

    class _Client:
        def __init__(self, *args, **kwargs):  # noqa: ARG002
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def request(self, method, url, **kwargs):  # noqa: ARG002
            return _Response()

    monkeypatch.setattr(http_provider, "assert_url_fetch_allowed", fake_assert_url_fetch_allowed)
    monkeypatch.setattr(http_provider, "create_http_client", _Client)

    definition = MentionDefinition(
        id="9f07e681-ae50-4719-96bc-92ddc08723e8",
        key="support_ticket",
        label="Support ticket",
        provider_key="http",
        source_config={"search_url_template": "https://tickets.example/search"},
    )

    with pytest.raises(MentionProviderError, match="result id"):
        await search_mentions(definition, query="login", limit=3)


@pytest.mark.asyncio
async def test_dynamic_mention_resolver_hydrates_custom_refs(monkeypatch):
    db = _DynamicMentionDb()

    async def get_test_database():
        return db

    monkeypatch.setattr("agentflow_core.mention_resolvers.dynamic_mentions.get_database", get_test_database)

    hydrated = await resolve_dynamic_mention_entities(
        [
            {
                "ref_system": "dynamic",
                "ref_type": "support_ticket",
                "ref_id": "TICK-1",
                "label": "Fallback",
                "metadata": {"mention_type_id": "9f07e681-ae50-4719-96bc-92ddc08723e8"},
            },
            {
                "ref_system": "dynamic",
                "ref_type": "support_ticket",
                "ref_id": "TICK-2",
                "label": "Fallback",
                "metadata": {"mention_type_id": "9f07e681-ae50-4719-96bc-92ddc08723e8"},
            },
        ]
    )

    assert [item["id"] for item in hydrated] == ["TICK-1", "TICK-2"]
    assert hydrated[0]["system"] == "dynamic"
    assert hydrated[0]["type"] == "support_ticket"
    assert hydrated[0]["mention_type_id"] == "9f07e681-ae50-4719-96bc-92ddc08723e8"
    assert hydrated[0]["content"] == "Ticket TICK-1: Login broken (Escalated)"
    assert db.lookups == ["9f07e681-ae50-4719-96bc-92ddc08723e8"]


@pytest.mark.asyncio
async def test_dynamic_mention_resolver_rejects_repaired_structured_refs(monkeypatch):
    db = _DynamicMentionDb()

    async def get_test_database():
        return db

    monkeypatch.setattr("agentflow_core.mention_resolvers.dynamic_mentions.get_database", get_test_database)

    hydrated = await resolve_dynamic_mention_entities(
        [
            {
                "ref_system": "dynamic",
                "ref_type": "support_ticket",
                "ref_id": "TICK-1",
                "metadata": {"mention_type_id": " 9f07e681-ae50-4719-96bc-92ddc08723e8"},
            },
        ]
    )

    assert hydrated == []
    assert db.lookups == []


@pytest.mark.asyncio
async def test_data_object_catalog_route_preserves_unsupported_diagnostics(monkeypatch):
    catalog = _data_object_route_catalog()

    async def allow_admin(_current_user, *, detail):
        _ = detail
        return True

    async def bind_context(**_kwargs):
        return None

    monkeypatch.setattr(mention_types_endpoint, "is_tenant_admin_principal", allow_admin)
    monkeypatch.setattr(mention_types_endpoint, "set_request_tool_context", bind_context)
    monkeypatch.setattr(
        mention_types_endpoint,
        "get_data_object_catalog_provider",
        lambda: SimpleNamespace(list_data_objects=lambda: _async_value(catalog)),
    )

    result = await list_mention_data_objects(SimpleNamespace(), None)

    assert [item.slug for item in result] == ["orders", "reservations"]
    assert result[0].fields[1].mention_unsupported_reason_code == "derived_field_resolver_required"
    assert "primary_key_field" not in result[0].model_dump(mode="json")
    assert result[1].mention_unsupported_reason_code == "primary_key_required"
    assert result[1].fields == []


@pytest.mark.asyncio
async def test_data_object_routes_report_missing_optional_provider_without_claiming_selectability(monkeypatch):
    log_calls: list[tuple[str, str | None, dict | None]] = []

    async def allow_admin(_current_user, *, detail):
        _ = detail
        return True

    async def bind_context(**_kwargs):
        return None

    def missing_provider():
        raise MentionProviderError("provider is not registered")

    def capture_warning(message, *, event=None, data=None):
        log_calls.append((message, event, data))

    monkeypatch.setattr(mention_types_endpoint, "is_tenant_admin_principal", allow_admin)
    monkeypatch.setattr(mention_types_endpoint, "set_request_tool_context", bind_context)
    monkeypatch.setattr(
        mention_types_endpoint,
        "get_data_object_catalog_provider",
        missing_provider,
    )
    monkeypatch.setattr(mention_types_endpoint.logger, "warning", capture_warning)

    catalog = await list_mention_data_objects(SimpleNamespace(), None)

    assert [item.model_dump(mode="json") for item in catalog] == [
        {
            "slug": "_data_object_catalog_provider",
            "name": "Data-object mention provider",
            "object_type": "managed",
            "mention_supported": False,
            "mention_unsupported_reason_code": "provider_not_available",
            "mention_unsupported_reason": "provider is not registered",
            "primary_key_fields": [],
            "fields": [],
            "warnings": [],
        }
    ]
    assert len(log_calls) == 1
    assert {call[1] for call in log_calls} == {"mention.data_object_catalog.unavailable"}
    assert {call[2]["reason_code"] for call in log_calls if call[2] is not None} == {"provider_not_available"}


@pytest.mark.asyncio
async def test_data_object_catalog_reports_redacted_provider_runtime_error(monkeypatch):
    async def allow_admin(_current_user, *, detail):
        _ = detail
        return True

    async def bind_context(**_kwargs):
        return None

    async def fail_catalog():
        raise MentionProviderError("GraphQL failed with authorization: Bearer super-secret-token-value")

    monkeypatch.setattr(mention_types_endpoint, "is_tenant_admin_principal", allow_admin)
    monkeypatch.setattr(mention_types_endpoint, "set_request_tool_context", bind_context)
    monkeypatch.setattr(
        mention_types_endpoint,
        "get_data_object_catalog_provider",
        lambda: SimpleNamespace(list_data_objects=fail_catalog),
    )
    monkeypatch.setattr(mention_types_endpoint.logger, "warning", lambda *_args, **_kwargs: None)

    result = await list_mention_data_objects(SimpleNamespace(), None)

    assert len(result) == 1
    assert result[0].mention_supported is False
    assert result[0].mention_unsupported_reason_code == "provider_runtime_error"
    assert result[0].mention_unsupported_reason == (
        "The data-object catalog request failed: GraphQL failed with authorization: [REDACTED]"
    )
    assert "super-secret-token-value" not in result[0].mention_unsupported_reason


@pytest.mark.asyncio
async def test_data_object_catalog_distinguishes_invalid_registered_provider(monkeypatch):
    async def allow_admin(_current_user, *, detail):
        _ = detail
        return True

    async def bind_context(**_kwargs):
        return None

    def invalid_provider():
        raise MentionProviderError("Registered provider has an incompatible implementation.")

    monkeypatch.setattr(mention_types_endpoint, "is_tenant_admin_principal", allow_admin)
    monkeypatch.setattr(mention_types_endpoint, "set_request_tool_context", bind_context)
    monkeypatch.setattr(mention_types_endpoint, "get_data_object_catalog_provider", invalid_provider)
    monkeypatch.setattr(mention_types_endpoint.logger, "warning", lambda *_args, **_kwargs: None)

    result = await list_mention_data_objects(SimpleNamespace(), None)

    assert len(result) == 1
    assert result[0].mention_unsupported_reason_code == "provider_not_available"
    assert result[0].mention_unsupported_reason == "Registered provider has an incompatible implementation."


async def _async_value(value):
    return value


def _data_object_route_catalog() -> list[MentionDataObject]:
    supported_field = {
        "id": "order_id",
        "label": "Order ID",
        "data_type": "string",
        "searchable": True,
        "filterable": True,
        "is_primary_key": True,
        "mention_supported": True,
    }
    unsupported_field = {
        "id": "scaled_kpi",
        "label": "Scaled KPI",
        "data_type": "number",
        "searchable": False,
        "filterable": False,
        "is_primary_key": False,
        "mention_supported": False,
        "mention_unsupported_reason_code": "derived_field_resolver_required",
        "mention_unsupported_reason": "Derived fields need a record-value resolver.",
    }
    return [
        MentionDataObject.model_validate(
            {
                "slug": "orders",
                "name": "Orders",
                "object_type": "managed",
                "mention_supported": True,
                "primary_key_fields": ["order_id"],
                "fields": [supported_field, unsupported_field],
            }
        ),
        MentionDataObject.model_validate(
            {
                "slug": "reservations",
                "name": "Reservations",
                "object_type": "managed",
                "mention_supported": False,
                "mention_unsupported_reason_code": "primary_key_required",
                "mention_unsupported_reason": "A stable primary key is required.",
                "primary_key_fields": [],
                "fields": [],
            }
        ),
    ]


def _data_object_with_unavailable_primary_key(
    slug: str,
    *,
    include_supported_field: bool,
) -> MentionDataObject:
    fields = [
        {
            "id": "record_id",
            "label": "Record ID",
            "data_type": "string",
            "searchable": False,
            "filterable": False,
            "is_primary_key": True,
            "mention_supported": False,
            "mention_unsupported_reason_code": "physical_column_required",
            "mention_unsupported_reason": "A synced physical primary key is required.",
        }
    ]
    if include_supported_field:
        fields.append(
            {
                "id": "name",
                "label": "Name",
                "data_type": "string",
                "searchable": True,
                "filterable": True,
                "is_primary_key": False,
                "mention_supported": True,
            }
        )
    return MentionDataObject.model_validate(
        {
            "slug": slug,
            "name": slug.replace("_", " ").title(),
            "object_type": "managed",
            "mention_supported": True,
            "primary_key_fields": ["record_id"],
            "fields": fields,
        }
    )


@pytest.mark.asyncio
async def test_preview_data_object_mention_returns_options_and_exact_context(monkeypatch):
    current_user = SimpleNamespace(tenant_name="acme", user_id="auth0|admin")

    async def require_admin(principal, *, detail):
        _ = detail
        assert principal is current_user
        return True

    async def set_context(**kwargs):
        assert kwargs == {"current_user": current_user, "credentials": None}

    async def search(definition, **kwargs):
        assert definition.provider_key == "contoso_data_object"
        assert definition.key == "support_case"
        assert definition.icon == "building_office"
        assert definition.icon_color == "blue"
        assert kwargs["query"] == "login"
        return [
            {
                "id": "case-1",
                "name": "Login broken",
                "icon": "building_office",
                "icon_color": "blue",
                "hover": {"fields": [{"label": "Status", "value": "Escalated"}]},
                "metadata": {},
            }
        ]

    async def hydrate(definition, **kwargs):
        assert definition.source_config["schema_slug"] == "cases"
        assert kwargs["ref_id"] == "case-1"
        return {"content": "<dynamic_mention_context>case-1</dynamic_mention_context>"}

    monkeypatch.setattr("agentflow_core.app.endpoints.mention_types.is_tenant_admin_principal", require_admin)
    monkeypatch.setattr("agentflow_core.app.endpoints.mention_types.set_request_tool_context", set_context)
    monkeypatch.setattr(
        "agentflow_core.app.endpoints.mention_types.get_data_object_catalog_provider",
        lambda: SimpleNamespace(key="contoso_data_object"),
    )
    monkeypatch.setattr("agentflow_core.app.endpoints.mention_types.search_mentions", search)
    monkeypatch.setattr("agentflow_core.app.endpoints.mention_types.hydrate_mention_context", hydrate)

    response = await preview_mention_data_object(
        MentionDataObjectPreviewRequest(
            mention_key="support_case",
            icon="building_office",
            icon_color="blue",
            source_config={
                "schema_slug": "cases",
                "label_field": "subject",
                "search_fields": ["subject"],
                "context_fields": ["subject", "status"],
            },
            query="login",
        ),
        current_user,
        None,
    )

    assert response.model_dump(mode="json") == {
        "options": [
            {
                "id": "case-1",
                "name": "Login broken",
                "subtitle": None,
                "icon": "building_office",
                "icon_color": "blue",
                "hover": {"fields": [{"label": "Status", "value": "Escalated"}]},
                "metadata": {},
            }
        ],
        "context": "<dynamic_mention_context>case-1</dynamic_mention_context>",
    }


@pytest.mark.asyncio
async def test_preview_data_object_mention_returns_structured_client_error(monkeypatch):
    current_user = SimpleNamespace(tenant_name="acme", user_id="auth0|admin")

    async def require_admin(principal, *, detail):
        _ = detail
        assert principal is current_user
        return True

    async def set_context(**kwargs):
        _ = kwargs

    async def search(*args, **kwargs):
        _ = (args, kwargs)
        raise MentionProviderError("search_fields contains unsupported field 'missing'")

    monkeypatch.setattr("agentflow_core.app.endpoints.mention_types.is_tenant_admin_principal", require_admin)
    monkeypatch.setattr("agentflow_core.app.endpoints.mention_types.set_request_tool_context", set_context)
    monkeypatch.setattr(
        "agentflow_core.app.endpoints.mention_types.get_data_object_catalog_provider",
        lambda: SimpleNamespace(key="contoso_data_object"),
    )
    monkeypatch.setattr("agentflow_core.app.endpoints.mention_types.search_mentions", search)

    with pytest.raises(ApiError) as exc_info:
        await preview_mention_data_object(
            MentionDataObjectPreviewRequest(
                mention_key="support_case",
                source_config={
                    "schema_slug": "cases",
                    "label_field": "subject",
                    "search_fields": ["missing"],
                    "context_fields": ["subject"],
                },
            ),
            current_user,
            None,
        )

    assert exc_info.value.status_code == 422
    assert exc_info.value.code == "mention_type_invalid"
    assert exc_info.value.message == "search_fields contains unsupported field 'missing'"


@pytest.mark.asyncio
async def test_preview_data_object_mention_requires_tenant_admin():
    # The tenant-admin check is the route's registry policy gate; FastAPI runs it
    # before the handler, so a non-admin never reaches request-context setup.
    route = next(
        r
        for r in mention_types_endpoint.router.routes
        if isinstance(r, APIRoute) and r.endpoint is preview_mention_data_object
    )
    assert [policy.id for policy in declared_policies(route.dependant)] == ["tenant_admin"]
    gates = _policy_gates(route.dependant)
    member = authenticated_principal_fixture(user_id="auth0|member", tenant_name="acme")

    with pytest.raises(ApiError) as exc_info:
        for gate in gates:
            await gate(member)

    assert exc_info.value.status_code == 403
    assert exc_info.value.code == "permission_denied"
    assert exc_info.value.message == "Tenant admin permission required for mention type changes."


def test_mention_type_validation_rejects_unknown_provider():
    request = MentionTypeCreateRequest(
        name="support_ticket",
        label="Support ticket",
        provider_key="missing_provider",
    )

    with pytest.raises(ApiError) as exc_info:
        _validate_definition_payload(request)

    assert exc_info.value.status_code == 422
    assert "not registered" in exc_info.value.message


def test_mention_type_update_validation_uses_existing_effective_definition():
    existing = MentionDefinition(
        id="9f07e681-ae50-4719-96bc-92ddc08723e8",
        key="support_ticket",
        label="Support ticket",
        provider_key="static",
    )

    _validate_definition_payload(MentionTypeUpdateRequest(label="Escalation ticket"), existing_definition=existing)


def test_mention_type_update_validation_rejects_invalid_effective_definition():
    existing = MentionDefinition(
        id="9f07e681-ae50-4719-96bc-92ddc08723e8",
        key="support_ticket",
        label="Support ticket",
        provider_key="static",
    )

    with pytest.raises(ApiError) as exc_info:
        _validate_definition_payload(
            MentionTypeUpdateRequest(source_config={"options": [{"id": " TICK-1", "name": "Login broken"}]}),
            existing_definition=existing,
        )

    assert exc_info.value.status_code == 422
    assert "options[0].id" in exc_info.value.message


def test_mention_definition_rejects_repaired_structured_values():
    with pytest.raises(ValueError):
        MentionDefinition(id="preview", key="Support_Ticket", label="Support ticket", provider_key="static")

    with pytest.raises(ValueError):
        MentionDefinition(id="preview", key="support_ticket", label="Support ticket", provider_key=" static")

    with pytest.raises(ValueError, match="Input should be '@', '#' or '/'"):
        MentionDefinition(
            id="preview", key="support_ticket", label="Support ticket", provider_key="static", trigger=" @"
        )

    with pytest.raises(ValueError, match="single CSS class token"):
        MentionDefinition(
            id="preview",
            key="support_ticket",
            label="Support ticket",
            provider_key="static",
            display_config={"badge_class": "badge primary"},
        )


def test_drawer_url_template_rejects_unsafe_urls():
    with pytest.raises(ValueError, match="root-relative or use http"):
        MentionDefinition(
            id="preview",
            key="support_ticket",
            label="Support ticket",
            provider_key="static",
            drawer_config={"kind": "url_template", "url_template": "javascript:alert(1)"},
        )

    with pytest.raises(ValueError, match="root-relative or use http"):
        MentionDefinition(
            id="preview",
            key="support_ticket",
            label="Support ticket",
            provider_key="static",
            drawer_config={"kind": "url_template", "url_template": "//example.com/tickets/{id}"},
        )


def test_mention_type_create_uses_keyword_tag_default_icon():
    request = MentionTypeCreateRequest(
        name="support_ticket",
        label="Support ticket",
    )

    assert request.icon == "keyword-tag"


def test_mention_type_create_rejects_availability_field():
    with pytest.raises(ValueError, match="available"):
        MentionTypeCreateRequest.model_validate(
            {"name": "support_ticket", "label": "Support ticket", "available": False}
        )


def test_mention_type_validation_rejects_invalid_static_options():
    request = MentionTypeCreateRequest(
        name="support_ticket",
        label="Support ticket",
        source_config={"options": [{"id": " TICK-1", "name": "Login broken"}]},
    )

    with pytest.raises(ApiError) as exc_info:
        _validate_definition_payload(request)

    assert exc_info.value.status_code == 422
    assert "options[0].id" in exc_info.value.message


@pytest.mark.asyncio
async def test_http_provider_hydrate_rejects_malformed_hydrate_url_template():
    definition = MentionDefinition(
        id="9f07e681-ae50-4719-96bc-92ddc08723e8",
        key="support_ticket",
        label="Support ticket",
        provider_key="http",
        source_config={
            "search_url_template": "https://tickets.example/search?q={query_urlencoded}",
            "hydrate_url_template": " ",
        },
    )

    with pytest.raises(MentionProviderError, match="hydrate_url_template"):
        await hydrate_mention_context(definition, ref_id="TICK-1")


@pytest.mark.asyncio
async def test_http_mention_hydrates_only_the_requested_record_fields(monkeypatch):
    from unittest.mock import AsyncMock

    provider = get_provider("http")
    definition = MentionDefinition(
        id="9f07e681-ae50-4719-96bc-92ddc08723e8",
        key="support_ticket",
        label="Support ticket",
        provider_key="http",
        source_config={
            "search_url_template": "https://tickets.example/search",
            "hydrate_url_template": "https://tickets.example/{ref_id}",
            "fields_path": "visible",
        },
    )
    payload = {"name": "Ticket", "private_notes": "internal", "visible": {"status": "open"}}
    request_json = AsyncMock(side_effect=[payload, {**payload, "visible": None}, [payload, payload]])
    monkeypatch.setattr(provider, "_request_json", request_json)

    hydrated = await provider.hydrate(definition, ref_id="TICK-1")
    assert hydrated.fields == {"status": "open"}
    with pytest.raises(MentionProviderError, match="fields path"):
        await provider.hydrate(definition, ref_id="TICK-1")
    with pytest.raises(MentionProviderError, match="single record"):
        await provider.hydrate(definition, ref_id="TICK-1")


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{}, {"name": None}, {"name": "   "}])
async def test_http_provider_hydrate_rejects_missing_or_blank_names(monkeypatch, payload):
    from agentflow_core.mentions import http_provider

    async def fake_assert_url_fetch_allowed(url: str) -> str:
        return url

    class _Response:
        status_code = 200

        def json(self):
            return payload

    class _Client:
        def __init__(self, *args, **kwargs):  # noqa: ARG002
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def request(self, method, url, **kwargs):  # noqa: ARG002
            return _Response()

    monkeypatch.setattr(http_provider, "assert_url_fetch_allowed", fake_assert_url_fetch_allowed)
    monkeypatch.setattr(http_provider, "create_http_client", _Client)

    definition = MentionDefinition(
        id="9f07e681-ae50-4719-96bc-92ddc08723e8",
        key="support_ticket",
        label="Support ticket",
        provider_key="http",
        source_config={
            "search_url_template": "https://tickets.example/search",
            "hydrate_url_template": "https://tickets.example/{ref_id}",
        },
    )

    with pytest.raises(MentionProviderError, match="name"):
        await get_provider("http").hydrate(definition, ref_id="TICK-1")


def test_builtin_mention_display_and_drawer_configs_are_structured():
    for definition in get_builtin_mention_definitions():
        assert definition.display_config["badge_style"]
        assert "type" not in definition.drawer_config


def test_drawer_and_hover_configs_reject_incomplete_kind_contracts():
    with pytest.raises(ValueError, match="requires record_type"):
        MentionDefinition(
            id="preview",
            key="ticket",
            label="Ticket",
            provider_key="static",
            drawer_config={"kind": "record"},
        )

    with pytest.raises(ValueError, match="requires panel"):
        MentionDefinition(
            id="preview",
            key="ticket",
            label="Ticket",
            provider_key="static",
            hover_config={"kind": "metadata_panel"},
        )


def test_structured_mention_configs_are_canonicalized_after_validation():
    definition = MentionDefinition(
        id="preview",
        key="ticket",
        label="Ticket",
        provider_key="static",
        display_config={},
        drawer_config={},
        hover_config={},
    )

    assert definition.display_config == {"badge_style": "default"}
    assert definition.drawer_config == {"kind": "none"}
    assert definition.hover_config == {"kind": "none", "preload": False}


def test_standalone_agentflow_has_generic_mention_providers():
    assert get_provider("static").custom_config_available is True
    assert get_provider("http").custom_config_available is False
    assert get_provider("knowledge_base").custom_config_available is False
    assert get_provider("file").custom_config_available is False


@pytest.mark.usefixtures("isolated_mention_providers")
def test_data_object_catalog_provider_selection_requires_one_explicit_capability():
    class _CatalogProvider(MentionSearchProvider):
        label = "Catalog"
        description = ""

        def __init__(self, key: str) -> None:
            self.key = key

        async def list_data_objects(self) -> list[MentionDataObject]:
            return []

    first = _CatalogProvider("first")
    restore_mention_providers({})
    mention_api.register_mention_provider(first)

    assert get_data_object_catalog_provider() is first

    mention_api.register_mention_provider(_CatalogProvider("second"))
    with pytest.raises(
        MentionProviderError,
        match="Multiple data-object mention catalog providers are registered: first, second",
    ):
        get_data_object_catalog_provider()

    restore_mention_providers({})
    with pytest.raises(MentionProviderError, match="No data-object mention catalog provider is registered"):
        get_data_object_catalog_provider()


def test_mention_discovery_rejects_unregistered_required_provider(monkeypatch):
    definition = MentionDefinition(
        id="system:support_ticket",
        key="support_ticket",
        label="Support ticket",
        provider_key="missing_provider",
    )

    definitions_before = mention_defaults.snapshot_mention_definitions()
    monkeypatch.setattr(
        "agentflow_core.mentions.providers.is_mention_provider_registered",
        lambda provider_key: provider_key != "missing_provider",
    )
    try:
        mention_defaults.restore_mention_definitions(
            mention_defaults.MentionDefinitionSnapshot(
                definitions={definition.key: definition}, sources={definition.key: ("framework", "test")}
            )
        )

        with pytest.raises(
            ValueError,
            match="unregistered required providers: missing_provider: support_ticket",
        ):
            mention_defaults._validate_registered_provider_references()
    finally:
        mention_defaults.restore_mention_definitions(definitions_before)


@pytest.mark.asyncio
async def test_resolve_endpoint_returns_live_names_and_marks_missing_entities(monkeypatch):
    """Badge resolution retains request IDs and never echoes an id back as a name."""
    from agentflow_core.app.endpoints.mention_types import MentionResolveRef, MentionResolveRequest, resolve_mentions

    requested_id = RealTestDataFactory.create_unique_id("knowledge-base")
    provider_id = RealTestDataFactory.create_unique_id("provider-knowledge-base")
    missing_id = RealTestDataFactory.create_unique_id("deleted-knowledge-base")
    empty_name_id = RealTestDataFactory.create_unique_id("nameless-knowledge-base")
    whitespace_name_id = RealTestDataFactory.create_unique_id("whitespace-knowledge-base")
    unavailable_diagnostics = []

    def capture_unavailable_diagnostic(message, *_args, event=None, data=None, **_kwargs):
        if event == "mention.resolve.unavailable":
            unavailable_diagnostics.append((message, event, data))

    class _Provider(MentionSearchProvider):
        key = "knowledge_base"
        label = "Knowledge bases"
        description = ""

        async def hydrate(self, definition, *, ref_id, ref=None):
            _ = (definition, ref)
            if ref_id == requested_id:
                return MentionHydrationResult(id=provider_id, name="Renamed Playbook")
            if ref_id == empty_name_id:
                return MentionHydrationResult(id=ref_id, name="")
            if ref_id == whitespace_name_id:
                return MentionHydrationResult(id=ref_id, name="   ")
            return None

    monkeypatch.setattr("agentflow_core.app.endpoints.mention_types.get_provider", lambda _key: _Provider())
    monkeypatch.setattr("agentflow_core.app.endpoints.mention_types.get_database", _fake_get_database())
    monkeypatch.setattr(
        "agentflow_core.app.endpoints.mention_types.set_request_tool_context", _noop_request_tool_context
    )
    monkeypatch.setattr(
        mention_types_endpoint.logger,
        "info",
        capture_unavailable_diagnostic,
    )

    response = await resolve_mentions(
        _http_request(),
        MentionResolveRequest(
            refs=[
                MentionResolveRef(type="system:knowledge_base", id=requested_id),
                MentionResolveRef(type="system:knowledge_base", id=missing_id),
                MentionResolveRef(type="system:knowledge_base", id=empty_name_id),
                MentionResolveRef(type="system:knowledge_base", id=whitespace_name_id),
                MentionResolveRef(type="system:knowledge_base", id=requested_id),
            ]
        ),
        authenticated_principal_fixture(user_id="u1", tenant_name="t1"),
        None,
    )

    # Duplicate refs collapse to one lookup.
    assert [(r.type, r.id, r.status, r.name) for r in response.results] == [
        ("system:knowledge_base", requested_id, "resolved", "Renamed Playbook"),
        ("system:knowledge_base", missing_id, "unavailable", None),
        ("system:knowledge_base", empty_name_id, "unavailable", None),
        ("system:knowledge_base", whitespace_name_id, "unavailable", None),
    ]
    assert unavailable_diagnostics == [
        (
            "Mention resolve returned unavailable",
            "mention.resolve.unavailable",
            {"type": "system:knowledge_base", "id": missing_id, "reason": "provider returned no identity"},
        ),
        (
            "Mention resolve returned unavailable",
            "mention.resolve.unavailable",
            {
                "type": "system:knowledge_base",
                "id": empty_name_id,
                "reason": "provider returned no display name",
            },
        ),
        (
            "Mention resolve returned unavailable",
            "mention.resolve.unavailable",
            {
                "type": "system:knowledge_base",
                "id": whitespace_name_id,
                "reason": "provider returned no display name",
            },
        ),
    ]


@pytest.mark.asyncio
async def test_resolve_endpoint_reports_unavailable_when_a_provider_cannot_hydrate(monkeypatch):
    """A provider without hydration must not fail the whole batch or invent a name."""
    from agentflow_core.app.endpoints.mention_types import MentionResolveRef, MentionResolveRequest, resolve_mentions

    requested_id = RealTestDataFactory.create_unique_id("knowledge-base")
    diagnostics = []

    class _NoHydrate(MentionSearchProvider):
        key = "knowledge_base"
        label = "Knowledge bases"
        description = ""

    monkeypatch.setattr("agentflow_core.app.endpoints.mention_types.get_provider", lambda _key: _NoHydrate())
    monkeypatch.setattr("agentflow_core.app.endpoints.mention_types.get_database", _fake_get_database())
    monkeypatch.setattr(
        "agentflow_core.app.endpoints.mention_types.set_request_tool_context", _noop_request_tool_context
    )
    monkeypatch.setattr(
        mention_types_endpoint.logger,
        "warning",
        lambda message, *, event=None, data=None: diagnostics.append((message, event, data)),
    )

    response = await resolve_mentions(
        _http_request(),
        MentionResolveRequest(refs=[MentionResolveRef(type="knowledge_base", id=requested_id)]),
        authenticated_principal_fixture(user_id="u1", tenant_name="t1"),
        None,
    )

    assert response.results[0].status == "unavailable"
    assert response.results[0].name is None
    assert diagnostics == [
        (
            "Mention resolve failed",
            "mention.resolve.failed",
            {
                "type": "knowledge_base",
                "id": requested_id,
                "error": "_NoHydrate does not implement mention hydration",
            },
        )
    ]


@pytest.mark.asyncio
async def test_resolve_endpoint_returns_drawer_behavior_from_the_current_definition(monkeypatch):
    """Click behavior follows the mention type today, not what the tag was written with.

    The request carries only ``type`` and ``id``, so a tenant retargeting a
    drawer applies to transcripts that were already persisted.
    """
    from agentflow_core.app.endpoints.mention_types import MentionResolveRef, MentionResolveRequest, resolve_mentions

    definition = MentionDefinition(
        id="system:support_ticket",
        key="support_ticket",
        label="Support ticket",
        provider_key="support_ticket",
        icon="ticket",
        icon_color="blue",
        drawer_config={"kind": "url_template", "url_template": "https://tickets.example.com/{id}"},
    )

    class _Provider(MentionSearchProvider):
        key = "support_ticket"
        label = "Support tickets"
        description = ""

        async def hydrate(self, definition, *, ref_id, ref=None):
            _ = (definition, ref)
            return MentionHydrationResult(id=ref_id, name="Printer is on fire")

    async def _list_mention_types(_db, *, include_unavailable):
        assert include_unavailable is True
        return [definition]

    monkeypatch.setattr("agentflow_core.app.endpoints.mention_types.list_mention_types", _list_mention_types)
    monkeypatch.setattr("agentflow_core.app.endpoints.mention_types.get_provider", lambda _key: _Provider())
    monkeypatch.setattr("agentflow_core.app.endpoints.mention_types.get_database", _fake_get_database())
    monkeypatch.setattr(
        "agentflow_core.app.endpoints.mention_types.set_request_tool_context", _noop_request_tool_context
    )

    response = await resolve_mentions(
        _http_request(),
        MentionResolveRequest(refs=[MentionResolveRef(type="support_ticket", id="T-1")]),
        authenticated_principal_fixture(user_id="u1", tenant_name="t1"),
        None,
    )

    result = response.results[0]
    assert result.status == "resolved"
    assert (result.icon, result.icon_color) == ("ticket", "blue")
    assert result.drawer is not None
    assert result.drawer.kind == "url_template"
    assert result.drawer.url_template == "https://tickets.example.com/{id}"


@pytest.mark.asyncio
async def test_resolve_endpoint_omits_drawer_behavior_for_missing_entities(monkeypatch):
    """An unavailable badge is not clickable, so it carries no click behavior."""
    from agentflow_core.app.endpoints.mention_types import MentionResolveRef, MentionResolveRequest, resolve_mentions

    class _Provider(MentionSearchProvider):
        key = "knowledge_base"
        label = "Knowledge bases"
        description = ""

        async def hydrate(self, definition, *, ref_id, ref=None):
            _ = (definition, ref_id, ref)
            return None

    monkeypatch.setattr("agentflow_core.app.endpoints.mention_types.get_provider", lambda _key: _Provider())
    monkeypatch.setattr("agentflow_core.app.endpoints.mention_types.get_database", _fake_get_database())
    monkeypatch.setattr(
        "agentflow_core.app.endpoints.mention_types.set_request_tool_context", _noop_request_tool_context
    )

    response = await resolve_mentions(
        _http_request(),
        MentionResolveRequest(refs=[MentionResolveRef(type="knowledge_base", id="kb-gone")]),
        authenticated_principal_fixture(user_id="u1", tenant_name="t1"),
        None,
    )

    assert response.results[0].status == "unavailable"
    assert response.results[0].drawer is None


@pytest.mark.asyncio
async def test_resolve_endpoint_loads_catalog_once_and_bounds_provider_concurrency(monkeypatch):
    from agentflow_core.app.endpoints.mention_types import (
        MENTION_RESOLVE_MAX_CONCURRENCY,
        MentionResolveRef,
        MentionResolveRequest,
        resolve_mentions,
    )

    class _CatalogDb:
        def __init__(self):
            self.custom_list_calls = 0
            self.availability_list_calls = 0

        async def list_db_mention_types(self, *, session=None):
            self.custom_list_calls += 1
            return []

        async def list_db_mention_type_availability(self, *, session=None):
            self.availability_list_calls += 1
            return {}

        async def get_db_mention_type(self, **_kwargs):
            raise AssertionError("mention resolution must not query one definition per reference")

        async def get_db_mention_type_availability(self, _key):
            raise AssertionError("mention resolution must not query availability per reference")

    class _Provider(MentionSearchProvider):
        key = "knowledge_base"
        label = "Knowledge bases"
        description = ""

        def __init__(self):
            self.active = 0
            self.max_active = 0
            self.reached_limit = asyncio.Event()
            self.release = asyncio.Event()

        async def hydrate(self, definition, *, ref_id, ref=None):
            _ = (definition, ref)
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            if self.active == MENTION_RESOLVE_MAX_CONCURRENCY:
                self.reached_limit.set()
            await self.release.wait()
            self.active -= 1
            return MentionHydrationResult(id=ref_id, name=f"Knowledge base {ref_id}")

    db = _CatalogDb()
    provider = _Provider()

    async def _get_database():
        return db

    monkeypatch.setattr("agentflow_core.app.endpoints.mention_types.get_provider", lambda _key: provider)
    monkeypatch.setattr("agentflow_core.app.endpoints.mention_types.get_database", _get_database)
    monkeypatch.setattr(
        "agentflow_core.app.endpoints.mention_types.set_request_tool_context", _noop_request_tool_context
    )

    refs = [MentionResolveRef(type="knowledge_base", id=f"kb-{index}") for index in range(20)]
    resolution = asyncio.create_task(
        resolve_mentions(
            _http_request(),
            MentionResolveRequest(refs=refs),
            authenticated_principal_fixture(user_id="u1", tenant_name="t1"),
            None,
        )
    )
    await asyncio.wait_for(provider.reached_limit.wait(), timeout=1)
    assert provider.max_active == MENTION_RESOLVE_MAX_CONCURRENCY
    provider.release.set()
    response = await resolution

    assert db.custom_list_calls == 1
    assert db.availability_list_calls == 1
    assert [result.id for result in response.results] == [ref.id for ref in refs]


@pytest.mark.asyncio
async def test_resolve_endpoint_uses_provider_bulk_hydration_once(monkeypatch):
    from agentflow_core.app.endpoints.mention_types import MentionResolveRef, MentionResolveRequest, resolve_mentions

    class _Provider(MentionSearchProvider):
        key = "knowledge_base"
        label = "Knowledge bases"
        description = ""

        def __init__(self):
            self.bulk_calls = 0

        async def hydrate(self, definition, *, ref_id, ref=None):
            raise AssertionError(f"per-reference hydration called for {ref_id}")

        async def hydrate_many(self, definition, *, ref_ids):
            _ = definition
            self.bulk_calls += 1
            return {ref_id: MentionHydrationResult(id=ref_id, name=f"Knowledge base {ref_id}") for ref_id in ref_ids}

    provider = _Provider()
    monkeypatch.setattr("agentflow_core.app.endpoints.mention_types.get_provider", lambda _key: provider)
    monkeypatch.setattr("agentflow_core.app.endpoints.mention_types.get_database", _fake_get_database())
    monkeypatch.setattr(
        "agentflow_core.app.endpoints.mention_types.set_request_tool_context", _noop_request_tool_context
    )
    refs = [MentionResolveRef(type="knowledge_base", id=f"kb-{index}") for index in range(4)]

    response = await resolve_mentions(
        _http_request(),
        MentionResolveRequest(refs=refs),
        authenticated_principal_fixture(user_id="u1", tenant_name="t1"),
        None,
    )

    assert provider.bulk_calls == 1
    assert [result.id for result in response.results] == [ref.id for ref in refs]


@pytest.mark.asyncio
async def test_file_mention_search_uses_database_scoped_visibility_before_limiting(monkeypatch):
    """Search must page over visible rows, rather than fetch and re-authorize a larger set."""
    from agentflow_core.mentions.core_providers import FileMentionProvider

    definition = MentionDefinition(id="system:file", key="file", label="File", provider_key="file")
    current_user = human_principal(subject="u1", tenant_name="t1")
    observed: dict[str, object] = {}

    async def _search(**kwargs):
        observed.update(kwargs)
        return [
            {"file_id": "file-1", "original_name": "Visible.pdf", "file_type": ".pdf"},
            {"file_id": "file-2", "original_name": "Also visible.pdf", "file_type": ".pdf"},
        ]

    monkeypatch.setattr("agentflow_core.mentions.core_providers.search_attachment_files", _search)
    monkeypatch.setattr(
        "agentflow_core.mentions.core_providers.current_is_tenant_admin", SimpleNamespace(get=lambda: False)
    )

    options = await FileMentionProvider().search(
        definition,
        query="visible",
        limit=2,
        context=SimpleNamespace(current_user=current_user, agent_id="agent-1"),
    )

    assert [option.id for option in options] == ["file-1", "file-2"]
    assert observed == {
        "query": "visible",
        "agent_id": "agent-1",
        "limit": 2,
        "viewer_user_id": current_user.user_id,
        "tenant": "t1",
    }


@pytest.mark.asyncio
async def test_every_builtin_mention_type_can_hydrate():
    """A type whose provider cannot hydrate renders every one of its badges unavailable."""
    from agentflow_core.mentions.defaults import get_builtin_mention_definitions
    from agentflow_core.mentions.providers import MentionSearchProvider, get_provider

    missing = [
        definition.key
        for definition in get_builtin_mention_definitions()
        if type(get_provider(definition.provider_key)).hydrate is MentionSearchProvider.hydrate
    ]
    assert missing == []


@pytest.mark.asyncio
async def test_hover_endpoint_returns_configured_rows_with_live_labels(monkeypatch):
    """Hover rows are read live, so a renamed field updates old transcripts."""
    from agentflow_core.app.endpoints.mention_types import MentionResolveRef, mention_hover

    definition = MentionDefinition(id="tenant:ticket", key="ticket", label="Ticket", provider_key="ticket_provider")

    class _Provider(MentionSearchProvider):
        key = "ticket_provider"
        label = "Tickets"
        description = ""

        async def hover(self, definition, *, ref_id):
            _ = (definition, ref_id)
            return MentionOptionHover(fields=[MentionOptionHoverField(label="Status", value="Escalated")])

    async def _get_mention_type(_db, _key):
        return definition

    monkeypatch.setattr("agentflow_core.app.endpoints.mention_types.get_mention_type", _get_mention_type)
    monkeypatch.setattr("agentflow_core.app.endpoints.mention_types.get_provider", lambda _key: _Provider())
    monkeypatch.setattr("agentflow_core.app.endpoints.mention_types.get_database", _fake_get_database())
    monkeypatch.setattr(
        "agentflow_core.app.endpoints.mention_types.set_request_tool_context", _noop_request_tool_context
    )

    response = await mention_hover(
        _http_request(),
        MentionResolveRef(type="ticket", id="TICK-1"),
        authenticated_principal_fixture(user_id="u1", tenant_name="t1"),
        None,
    )

    assert [(field.label, field.value) for field in response.fields] == [("Status", "Escalated")]


@pytest.mark.asyncio
async def test_hover_endpoint_is_empty_for_a_type_with_no_hover(monkeypatch):
    """A provider with nothing configured yields no rows rather than an error."""
    from agentflow_core.app.endpoints.mention_types import MentionResolveRef, mention_hover

    definition = MentionDefinition(id="tenant:ticket", key="ticket", label="Ticket", provider_key="ticket_provider")

    class _Provider(MentionSearchProvider):
        key = "ticket_provider"
        label = "Tickets"
        description = ""

    async def _get_mention_type(_db, _key):
        return definition

    monkeypatch.setattr("agentflow_core.app.endpoints.mention_types.get_mention_type", _get_mention_type)
    monkeypatch.setattr("agentflow_core.app.endpoints.mention_types.get_provider", lambda _key: _Provider())
    monkeypatch.setattr("agentflow_core.app.endpoints.mention_types.get_database", _fake_get_database())
    monkeypatch.setattr(
        "agentflow_core.app.endpoints.mention_types.set_request_tool_context", _noop_request_tool_context
    )

    response = await mention_hover(
        _http_request(),
        MentionResolveRef(type="ticket", id="TICK-1"),
        authenticated_principal_fixture(user_id="u1", tenant_name="t1"),
        None,
    )

    assert response.fields == []


class _MentionLookupDb:
    """Single-row lookups as the database serves them to ``get_mention_type``."""

    def __init__(self, rows: list[dict[str, object]]):
        self.rows = rows

    async def get_db_mention_type(self, *, id=None, key=None):
        row_id = str(UUID(id)) if id is not None else None  # the uuid column normalises its input
        return next((row for row in self.rows if row["id"] == row_id or row["key"] == key), None)

    async def get_db_mention_type_availability(self, _key):
        return None


def _custom_mention_row(*, id: str, key: str, label: str) -> dict[str, object]:
    return {
        "id": id,
        "key": key,
        "label": label,
        "description": "",
        "trigger": "@",
        "icon": "task",
        "icon_color": "gray",
        "provider_key": "static",
        "source_config": {},
        "display_config": {},
        "drawer_config": {},
        "hover_config": {},
        "enrichment_config": {},
        "created_by_user_id": "auth0|user",
        "created_at": None,
        "updated_at": None,
    }


@pytest.mark.asyncio
async def test_in_memory_id_lookup_matches_the_single_row_id_lookup():
    """Agent mention search finds a type by id over read rows exactly as ``get_mention_type_by_id`` does."""
    builtin = get_builtin_mention_definitions()[0]
    row_id = "abcd1234-abcd-1234-abcd-1234abcd1234"
    rows = [
        # A tenant row that shares a system key.
        _custom_mention_row(id="9f07e681-ae50-4719-96bc-92ddc08723e8", key=builtin.key, label="first")
        | {"trigger": builtin.trigger},
        _custom_mention_row(id=row_id, key="type_a", label="zzz last"),
    ]
    db = _MentionLookupDb(rows)

    for lookup in (builtin.id, row_id, "5c1d2f0e-0000-4000-8000-000000000001"):
        assert find_mention_type_by_id(rows, {}, lookup) == await get_mention_type_by_id(db, lookup), lookup
    assert find_mention_type_by_id(rows, {}, builtin.id).is_system is True
    assert find_mention_type_by_id(rows, {}, row_id).key == "type_a"
    # A key is not an id.
    assert find_mention_type_by_id(rows, {}, "type_a") is None
    assert await get_mention_type_by_id(db, "type_a") is None


@pytest.fixture(autouse=True)
def use_mention_store_double(monkeypatch):
    monkeypatch.setattr("agentflow_core.context.entity_resolvers.MentionTypeStore", lambda db: db)
    monkeypatch.setattr("agentflow_core.mentions.catalog.MentionTypeStore", lambda db: db)
    monkeypatch.setattr("agentflow_core.app.endpoints.mention_types.MentionTypeStore", lambda db: db)
