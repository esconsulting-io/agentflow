from __future__ import annotations

from types import SimpleNamespace
from typing import get_args

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
import pytest

from app.endpoints import mention_types as mention_types_endpoint
from app.endpoints.management import _validate_agent_mention_type_keys
from app.endpoints.mention_types import (
    MentionDataObjectPreviewRequest,
    MentionTypeAvailabilityUpdate,
    MentionTypeCreateRequest,
    MentionTypeUpdateRequest,
    _definition_response,
    _guard_editable_definition,
    _guard_unreferenced_definition,
    _guard_user_created_definition,
    _list_agent_mention_types,
    _validate_definition_payload,
    get_agent_mention_manifest,
    get_mention_data_object_catalog,
    get_mention_data_objects,
    preview_mention_data_object,
    update_mention_type_availability,
)
from app.endpoints.shared import AgentConfigUpdate
from framework.context.resolvers.dynamic_mentions import resolve_dynamic_mention_entities
from framework.mentions import defaults as mention_defaults
from framework.mentions.catalog import get_mention_type, list_mention_types, mention_type_to_dict
from framework.mentions.defaults import get_builtin_mention_definitions
from framework.mentions.models import (
    MENTION_TRIGGER_OPTIONS,
    DataObjectMentionConfig,
    MentionDataObject,
    MentionDefinition,
    MentionHydrationResult,
    MentionOptionHover,
    MentionOptionHoverField,
    MentionSearchContext,
    MentionTrigger,
)
from framework.mentions.providers import (
    MentionProviderError,
    MentionSearchProvider,
    get_provider,
    hydrate_mention_context,
    search_mentions,
)


def _fake_get_database():
    class _Db:
        async def get_db_mention_type_availability(self, _key):
            return None

        async def get_db_mention_type(self, **_kwargs):
            return None

    async def _get():
        return _Db()

    return _get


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

    async def list_db_mention_type_availability(self):
        return self.availability

    async def list_db_mention_types(self):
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


class _MentionReferenceDb:
    def __init__(self, references: list[dict[str, str]]):
        self.references = references

    async def list_agent_mention_type_references(self, mention_type_key: str):
        assert mention_type_key == "support_ticket"
        return self.references


def _load_syncly_mention_pack() -> None:
    import content_packs.syncly.mentions.MENTIONS  # noqa: F401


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
        payload.update({"key": "support_ticket", "label": "Support ticket"})

    with pytest.raises(ValueError, match="trigger"):
        request_type.model_validate(payload)


@pytest.mark.asyncio
async def test_custom_slash_mention_coexists_with_builtin_slash_mentions():
    class _SlashMentionDb(_ListMentionDb):
        async def list_db_mention_types(self):
            rows = await super().list_db_mention_types()
            return [{**row, "trigger": "/"} for row in rows]

    definitions = await list_mention_types(_SlashMentionDb())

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
    assert definition.is_enabled is False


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
                    "name": "Login is broken",
                    "subtitle": "Priority <high>",
                    "status": "Escalated <script>",
                }
            ]
        },
        enrichment_config={"template": "Ticket {id}: {name} is {status}"},
    )

    options = await search_mentions(definition, query="login", limit=5)
    hydrated = await hydrate_mention_context(definition, ref_id="TICK-1")

    assert options[0]["id"] == "TICK-1"
    assert options[0]["subtitle"] == "Priority <high>"
    assert hydrated is not None
    assert hydrated["system"] == "dynamic"
    assert hydrated["type"] == "support_ticket"
    assert hydrated["content"] == "Ticket TICK-1: Login is broken is Escalated &lt;script&gt;"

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


def test_mention_type_public_dict_omits_source_config_secrets():
    definition = MentionDefinition(
        id="9f07e681-ae50-4719-96bc-92ddc08723e8",
        key="support_ticket",
        label="Support ticket",
        provider_key="http",
        source_config={
            "search_url_template": "https://tickets.example/search",
            "headers": {"authorization": "Bearer secret-token"},
        },
    )

    public_payload = mention_type_to_dict(definition, include_source_config=False)
    internal_payload = mention_type_to_dict(definition)

    assert "source_config" not in public_payload
    assert public_payload["locked"] is True
    assert public_payload["source"] == "tenant"
    assert public_payload["origin"] == "system"
    assert internal_payload["source_config"]["headers"]["authorization"] == "Bearer secret-token"

    user_payload = mention_type_to_dict(
        definition.model_copy(update={"created_by_user_id": "auth0|user"}),
        include_source_config=False,
    )
    assert user_payload["locked"] is False
    assert user_payload["source"] == "tenant"
    assert user_payload["origin"] == "user"


@pytest.mark.asyncio
async def test_definition_response_uses_public_mention_contract():
    payload = await _definition_response(_MentionDb(), "support_ticket")

    assert "source_config" not in payload
    assert payload["key"] == "support_ticket"


@pytest.mark.asyncio
async def test_definition_details_omits_source_config_by_default(monkeypatch):
    async def get_database():
        return _MentionDb()

    monkeypatch.setattr(mention_types_endpoint, "get_database", get_database)

    payload = await mention_types_endpoint.get_mention_type_details(
        "support_ticket",
        current_user=SimpleNamespace(user_id="auth0|user"),
    )

    assert "source_config" not in payload


@pytest.mark.asyncio
async def test_definition_response_can_include_admin_edit_config():
    payload = await _definition_response(
        _DynamicMentionDb(),
        "support_ticket",
        include_source_config=True,
    )

    assert payload["source_config"] == {
        "options": [
            {"id": "TICK-1", "name": "Login broken", "status": "Escalated"},
            {"id": "TICK-2", "name": "Export slow", "status": "Open"},
        ]
    }
    assert payload["key"] == "support_ticket"


@pytest.mark.asyncio
async def test_definition_details_authorizes_before_loading_admin_edit_config(monkeypatch):
    principal = SimpleNamespace(user_id="auth0|user")
    authorization_attempts = []

    async def deny_admin(current_user):
        authorization_attempts.append(current_user)
        raise HTTPException(status_code=403, detail="Tenant admin required.")

    async def fail_if_database_is_loaded():
        raise AssertionError("source configuration must be authorized before database access")

    monkeypatch.setattr(mention_types_endpoint, "_require_mention_type_admin", deny_admin)
    monkeypatch.setattr(mention_types_endpoint, "get_database", fail_if_database_is_loaded)

    with pytest.raises(HTTPException) as exc:
        await mention_types_endpoint.get_mention_type_details(
            "support_ticket",
            include_source_config=True,
            current_user=principal,
        )

    assert exc.value.status_code == 403
    assert authorization_attempts == [principal]


@pytest.mark.asyncio
async def test_create_endpoint_returns_saved_edit_config(monkeypatch):
    request = MentionTypeCreateRequest(
        key="priority",
        label="Priority",
        trigger="/",
        provider_key="static",
        source_config={"options": [{"id": "high", "name": "High"}]},
    )
    principal = SimpleNamespace(user_id="auth0|user", tenant_name="tenant-a")
    response_calls: list[tuple[str, bool]] = []

    class _Db:
        async def create_db_mention_type(self, **kwargs):
            assert kwargs["created_by_user_id"] == "auth0|user"
            assert kwargs["trigger"] == "/"
            assert kwargs["source_config"] == request.source_config
            return {"id": "11111111-2222-4333-8444-555555555555"}

    async def _allow_admin(_current_user):
        return None

    async def _get_database():
        return _Db()

    async def _get_mention_type(_db, _id_or_key):
        return None

    async def _require_source_available(_definition):
        return None

    async def _definition_response(_db, id_or_key, *, include_source_config=False):
        response_calls.append((id_or_key, include_source_config))
        return {"id": id_or_key, "source_config": request.source_config}

    monkeypatch.setattr(mention_types_endpoint, "_require_mention_type_admin", _allow_admin)
    monkeypatch.setattr(mention_types_endpoint, "get_database", _get_database)
    monkeypatch.setattr(mention_types_endpoint, "get_mention_type", _get_mention_type)
    monkeypatch.setattr(mention_types_endpoint, "_require_source_available", _require_source_available)
    monkeypatch.setattr(mention_types_endpoint, "_definition_response", _definition_response)
    monkeypatch.setattr(mention_types_endpoint, "invalidate_tenant_prompt_block_cache", lambda _tenant: None)

    response = await mention_types_endpoint.create_mention_type(request, current_user=principal)

    assert response["source_config"] == request.source_config
    assert response_calls == [("11111111-2222-4333-8444-555555555555", True)]


@pytest.mark.asyncio
async def test_update_endpoint_returns_saved_edit_config(monkeypatch):
    definition = MentionDefinition(
        id="11111111-2222-4333-8444-555555555555",
        key="priority",
        label="Priority",
        provider_key="static",
        source_config={"options": [{"id": "high", "name": "High"}]},
        created_by_user_id="auth0|user",
    )
    principal = SimpleNamespace(user_id="auth0|user", tenant_name="tenant-a")
    response_calls: list[tuple[str, bool]] = []

    class _Db:
        async def update_db_mention_type(self, mention_id, **kwargs):
            assert mention_id == definition.id
            assert kwargs["label"] == "Request priority"
            return {"id": mention_id}

    async def _allow_admin(_current_user):
        return None

    async def _get_database():
        return _Db()

    async def _get_mention_type(_db, _id_or_key):
        return definition

    async def _definition_response(_db, id_or_key, *, include_source_config=False):
        response_calls.append((id_or_key, include_source_config))
        return {
            "id": id_or_key,
            "label": "Request priority",
            "source_config": definition.source_config,
        }

    monkeypatch.setattr(mention_types_endpoint, "_require_mention_type_admin", _allow_admin)
    monkeypatch.setattr(mention_types_endpoint, "get_database", _get_database)
    monkeypatch.setattr(mention_types_endpoint, "get_mention_type", _get_mention_type)
    monkeypatch.setattr(mention_types_endpoint, "_definition_response", _definition_response)
    monkeypatch.setattr(mention_types_endpoint, "invalidate_tenant_prompt_block_cache", lambda _tenant: None)

    response = await mention_types_endpoint.update_mention_type(
        MentionTypeUpdateRequest(label="Request priority"),
        id_or_key=definition.id,
        current_user=principal,
    )

    assert response["source_config"] == definition.source_config
    assert response_calls == [(definition.id, True)]


@pytest.mark.asyncio
async def test_delete_endpoint_rejects_creatorless_legacy_mention(monkeypatch):
    definition = MentionDefinition(
        id="11111111-2222-4333-8444-555555555555",
        key="legacy",
        label="Legacy",
        provider_key="static",
    )

    class _Db:
        async def list_agent_mention_type_references(self, _key):
            raise AssertionError("ownership must be checked before references")

    async def _allow_admin(_current_user):
        return None

    async def _get_database():
        return _Db()

    async def _get_mention_type(_db, _id_or_key):
        return definition

    monkeypatch.setattr(mention_types_endpoint, "_require_mention_type_admin", _allow_admin)
    monkeypatch.setattr(mention_types_endpoint, "get_database", _get_database)
    monkeypatch.setattr(mention_types_endpoint, "get_mention_type", _get_mention_type)

    with pytest.raises(HTTPException, match="system-managed") as exc:
        await mention_types_endpoint.delete_mention_type(
            definition.id,
            current_user=SimpleNamespace(user_id="auth0|user", tenant_name="tenant-a"),
        )

    assert exc.value.status_code == 409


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
    with pytest.raises(HTTPException, match="cannot be edited from settings") as unsupported:
        _guard_editable_definition(definition)
    assert unsupported.value.status_code == 409

    with pytest.raises(HTTPException, match="system-managed") as system:
        _guard_editable_definition(definition.model_copy(update={"is_system": True}))
    assert system.value.status_code == 409


def test_edit_config_guard_treats_missing_provider_as_server_error(monkeypatch):
    definition = MentionDefinition(
        id="tenant:orphaned",
        key="orphaned",
        label="Orphaned",
        provider_key="missing_provider",
        created_by_user_id="auth0|user",
    )

    def get_missing_provider(_provider_key):
        raise MentionProviderError("Mention provider 'missing_provider' is not registered.")

    monkeypatch.setattr(mention_types_endpoint, "get_provider", get_missing_provider)

    with pytest.raises(HTTPException, match="not registered") as exc:
        _guard_editable_definition(definition)

    assert exc.value.status_code == 500


def test_user_created_guard_rejects_creatorless_legacy_mentions():
    definition = MentionDefinition(
        id="tenant:legacy",
        key="legacy",
        label="Legacy",
        provider_key="static",
    )

    with pytest.raises(HTTPException, match="system-managed") as exc:
        _guard_user_created_definition(definition)

    assert exc.value.status_code == 409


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
    from framework.mentions import http_provider

    async def fake_assert_url_fetch_allowed(url: str) -> str:
        assert url == "https://tickets.example/search?q=login&limit=3"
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
            assert url == "https://tickets.example/search?q=login&limit=3"
            assert kwargs["headers"] == {"x-api-key": "test-key"}
            return _Response()

    monkeypatch.setattr(http_provider, "assert_url_fetch_allowed", fake_assert_url_fetch_allowed)
    monkeypatch.setattr(http_provider.httpx, "AsyncClient", _Client)

    definition = MentionDefinition(
        id="9f07e681-ae50-4719-96bc-92ddc08723e8",
        key="support_ticket",
        label="Support ticket",
        provider_key="http",
        source_config={
            "search_url_template": "https://tickets.example/search?q={query_urlencoded}&limit={limit}",
            "headers": {"x-api-key": "test-key"},
            "results_path": "items",
            "id_path": "ticket.id",
            "name_path": "ticket.title",
            "subtitle_path": "status",
        },
    )

    options = await search_mentions(definition, query="login", limit=3)

    assert options[0]["id"] == "TICK-1"
    assert options[0]["name"] == "Login broken"
    assert options[0]["subtitle"] == "Escalated"
    assert options[0]["metadata"]["ref_system"] == "dynamic"


@pytest.mark.asyncio
async def test_http_provider_metadata_cannot_override_context_ref_contract(monkeypatch):
    from framework.mentions import http_provider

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
    monkeypatch.setattr(http_provider.httpx, "AsyncClient", _Client)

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
    from framework.mentions import http_provider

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
    monkeypatch.setattr(http_provider.httpx, "AsyncClient", _Client)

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

    monkeypatch.setattr("framework.context.resolvers.dynamic_mentions.get_database", get_test_database)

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

    monkeypatch.setattr("framework.context.resolvers.dynamic_mentions.get_database", get_test_database)

    hydrated = await resolve_dynamic_mention_entities(
        [
            {
                "ref_system": "dynamic",
                "ref_type": "support_ticket",
                "ref_id": " TICK-1",
                "metadata": {"mention_type_id": "9f07e681-ae50-4719-96bc-92ddc08723e8"},
            },
            {
                "ref_system": "dynamic",
                "ref_type": "support_ticket",
                "ref_id": "TICK-1",
                "metadata": {"mention_type_id": " 9f07e681-ae50-4719-96bc-92ddc08723e8"},
            },
        ]
    )

    assert hydrated == []
    assert db.lookups == ["9f07e681-ae50-4719-96bc-92ddc08723e8"]


@pytest.mark.asyncio
async def test_crm_provider_searches_syncly_accounts(monkeypatch):
    _load_syncly_mention_pack()

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):  # noqa: ARG001
        assert operation_name == "SearchSynclyAccounts"
        assert variables == {"input": {"limit": 5, "query": "acme"}}
        assert kwargs["prefer_internal_auth"] is True
        return {
            "searchSynclyAccounts": {
                "data": [
                    {
                        "accountId": "acct_123",
                        "accountName": "Acme Corp",
                        "website": "https://acme.example",
                        "healthFlag": "green",
                    }
                ]
            }
        }

    monkeypatch.setattr("content_packs.syncly.mentions.providers.execute_graphql", fake_execute_graphql)
    definition = next(item for item in get_builtin_mention_definitions() if item.key == "account")

    options = await search_mentions(definition, query="acme", limit=5)

    assert options == [
        {
            "id": "acct_123",
            "name": "Acme Corp",
            "subtitle": "https://acme.example | green",
            "icon": "building_office",
            "icon_color": "gray",
            "metadata": {
                "ref_system": "crm",
                "ref_type": "account",
                "mention_type_key": "account",
                "website": "https://acme.example",
                "health_flag": "green",
            },
        }
    ]


@pytest.mark.asyncio
async def test_email_thread_provider_overfetches_before_dedup_and_omits_page_local_count(monkeypatch):
    _load_syncly_mention_pack()

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):  # noqa: ARG001
        assert operation_name == "SearchSynclyEmails"
        assert variables == {"input": {"limit": 6, "query": "acme", "repIds": ["self"]}}
        assert kwargs["prefer_internal_auth"] is True
        return {
            "searchSynclyEmails": {
                "data": [
                    {
                        "emailId": "email-1",
                        "threadId": "thread-1",
                        "subject": "Renewal",
                        "from": [{"email": "sender@example.com"}],
                        "messageTimestamp": "2026-07-03T12:00:00Z",
                    },
                    {
                        "emailId": "email-2",
                        "threadId": "thread-1",
                        "subject": "Renewal",
                        "from": [{"email": "sender@example.com"}],
                        "messageTimestamp": "2026-07-03T12:01:00Z",
                    },
                    {
                        "emailId": "email-3",
                        "threadId": "thread-2",
                        "subject": "Expansion",
                        "from": [{"email": "buyer@example.com"}],
                        "messageTimestamp": "2026-07-03T13:00:00Z",
                    },
                ]
            }
        }

    monkeypatch.setattr("content_packs.syncly.mentions.providers.execute_graphql", fake_execute_graphql)
    definition = next(item for item in get_builtin_mention_definitions() if item.key == "email_thread")

    options = await search_mentions(definition, query="acme", limit=2)

    assert [option["id"] for option in options] == ["thread-1", "thread-2"]
    assert "thread_email_count" not in options[0]["metadata"]
    assert "1 email" not in options[0]["subtitle"]
    assert "2 emails" not in options[0]["subtitle"]


@pytest.mark.asyncio
async def test_slack_conversation_search_reuses_short_ttl_directory_cache(monkeypatch):
    _load_syncly_mention_pack()
    from content_packs.syncly.mentions import providers as syncly_providers

    syncly_providers._SLACK_CONVERSATION_CACHE.clear()
    calls: list[dict[str, object]] = []

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        calls.append({"operation_name": operation_name, "variables": variables})
        assert kwargs["prefer_internal_auth"] is True
        assert "integrationUuid" not in query
        assert "teamId" not in query
        assert "workspaceName" not in query
        assert "workspaceDomain" not in query
        return {
            "slackConversations": [
                {
                    "id": "C123",
                    "name": "general",
                    "conversation_type": "public_channel",
                },
                {
                    "id": "G123",
                    "name": "leadership",
                    "conversation_type": "private_channel",
                },
            ]
        }

    monkeypatch.setattr("content_packs.syncly.mentions.providers.execute_graphql", fake_execute_graphql)
    provider = get_provider("slack")
    public_definition = next(item for item in get_builtin_mention_definitions() if item.key == "public_channel")
    private_definition = next(item for item in get_builtin_mention_definitions() if item.key == "private_channel")
    context = MentionSearchContext(
        current_user=SimpleNamespace(user_id="auth0|user", tenant_name="tenant-a"),
        agent_id="agent-1",
    )

    public_options = await provider.search(public_definition, query="gen", limit=5, context=context)
    private_options = await provider.search(private_definition, query="lead", limit=5, context=context)

    assert [option.id for option in public_options] == ["C123"]
    assert [option.id for option in private_options] == ["G123"]
    assert public_options[0].subtitle is None
    assert "workspace_name" not in public_options[0].metadata
    assert calls == [{"operation_name": "SlackConversations", "variables": {"includeDirectMessages": True}}]


@pytest.mark.asyncio
async def test_slack_user_search_uses_current_api_schema(monkeypatch):
    _load_syncly_mention_pack()

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        assert operation_name == "SlackUsers"
        assert variables == {"query": "dana", "limit": 5}
        assert kwargs["prefer_internal_auth"] is True
        assert "integrationUuid" not in query
        assert "teamId" not in query
        assert "workspaceName" not in query
        assert "workspaceDomain" not in query
        return {
            "slackUsers": [
                {
                    "id": "U123",
                    "display_name": "Dana",
                    "real_name": "Dana Scully",
                    "email": "dana@example.com",
                    "is_bot": False,
                    "is_deleted": False,
                }
            ]
        }

    monkeypatch.setattr("content_packs.syncly.mentions.providers.execute_graphql", fake_execute_graphql)
    provider = get_provider("slack")
    definition = next(item for item in get_builtin_mention_definitions() if item.key == "user")

    options = await provider.search(definition, query="dana", limit=5)

    assert [option.id for option in options] == ["U123"]
    assert options[0].subtitle == "dana@example.com"
    assert options[0].metadata["slack_user_id"] == "U123"
    assert "workspace_name" not in options[0].metadata


@pytest.mark.asyncio
async def test_syncly_data_object_provider_lists_searches_and_hydrates_records(monkeypatch):
    _load_syncly_mention_pack()
    calls: list[tuple[str, dict]] = []
    long_hover_label = "Status " + ("label" * 20)
    long_hover_value = "Escalated " + ("value" * 60)

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        calls.append((operation_name, variables or {}))
        assert kwargs["prefer_internal_auth"] is True
        assert kwargs["max_attempts"] == 1
        if operation_name == "ListMentionDataObjectCatalog":
            return {
                "dataObjectMentionCatalog": [
                    {
                        "slug": "cases",
                        "name": "Cases",
                        "objectType": "managed",
                        "mentionSupported": True,
                        "mentionUnsupportedReasonCode": None,
                        "mentionUnsupportedReason": None,
                        "primaryKeyFields": ["tenant_id", "case_id"],
                        "warnings": [],
                        "fields": [
                            {
                                "id": "tenant_id",
                                "label": "Tenant ID",
                                "dataType": "string",
                                "searchable": False,
                                "filterable": True,
                                "isPrimaryKey": True,
                                "mentionSupported": True,
                                "mentionUnsupportedReasonCode": None,
                                "mentionUnsupportedReason": None,
                            },
                            {
                                "id": "case_id",
                                "label": "Case ID",
                                "dataType": "string",
                                "searchable": True,
                                "filterable": True,
                                "isPrimaryKey": True,
                                "mentionSupported": True,
                                "mentionUnsupportedReasonCode": None,
                                "mentionUnsupportedReason": None,
                            },
                            {
                                "id": "subject",
                                "label": "Subject",
                                "dataType": "string",
                                "searchable": True,
                                "filterable": True,
                                "isPrimaryKey": False,
                                "mentionSupported": True,
                                "mentionUnsupportedReasonCode": None,
                                "mentionUnsupportedReason": None,
                            },
                            {
                                "id": "case_number",
                                "label": "Case Number",
                                "dataType": "string",
                                "searchable": True,
                                "filterable": True,
                                "isPrimaryKey": False,
                                "mentionSupported": True,
                                "mentionUnsupportedReasonCode": None,
                                "mentionUnsupportedReason": None,
                            },
                            {
                                "id": "status",
                                "label": long_hover_label,
                                "dataType": "string",
                                "searchable": True,
                                "filterable": True,
                                "isPrimaryKey": False,
                                "mentionSupported": True,
                                "mentionUnsupportedReasonCode": None,
                                "mentionUnsupportedReason": None,
                            },
                            {
                                "id": "description",
                                "label": "Description",
                                "dataType": "string",
                                "searchable": True,
                                "filterable": True,
                                "isPrimaryKey": False,
                                "mentionSupported": True,
                                "mentionUnsupportedReasonCode": None,
                                "mentionUnsupportedReason": None,
                            },
                        ],
                    }
                ]
            }
        if operation_name == "SearchMentionDataObject":
            assert "searchDataObjectRecords" in query
            assert "fields {" in query
            return {
                "searchDataObjectRecords": {
                    "fields": [
                        {
                            "id": field_id,
                            "label": label,
                            "dataType": "string",
                            "searchable": True,
                            "filterable": True,
                            "isPrimaryKey": False,
                        }
                        for field_id, label in (
                            ("subject", "Subject"),
                            ("status", long_hover_label),
                            ("description", "Description"),
                            ("case_number", "Case Number"),
                        )
                    ],
                    "data": [
                        {
                            "id": "ck1.opaque-case-reference",
                            "data": {
                                "tenant_id": "tenant-a",
                                "case_id": "case-1",
                                "case_number": "000123",
                                "subject": "Login broken",
                                "status": long_hover_value,
                                "description": "Customer cannot sign in.",
                            },
                        }
                    ],
                }
            }
        assert operation_name in {"HydrateMentionDataObject", "HoverMentionDataObject"}
        assert "dataObjectRecord" in query
        return {
            "dataObjectRecord": {
                "id": "ck1.opaque-case-reference",
                "data": {
                    "tenant_id": "tenant-a",
                    "case_id": "case-1",
                    "case_number": "000123",
                    "subject": "Login broken",
                    "status": long_hover_value,
                    "description": "Customer cannot sign in.",
                },
            }
        }

    monkeypatch.setattr(
        "content_packs.syncly.mentions.data_object_provider.execute_graphql",
        fake_execute_graphql,
    )
    provider = get_provider("syncly_data_object")
    data_objects = await provider.list_data_objects()
    definition = MentionDefinition(
        id="9f07e681-ae50-4719-96bc-92ddc08723e8",
        key="support_case",
        label="Support case",
        provider_key="syncly_data_object",
        source_config={
            "schema_slug": "cases",
            "label_field": "subject",
            "subtitle_fields": ["status"],
            "hover_fields": ["status", "description"],
            "search_fields": ["subject", "case_number"],
            "context_fields": ["case_number", "subject", "status"],
            "filters": {
                "join": "and",
                "filters": [{"field": "status", "operator": "not_equals", "value": "Closed"}],
            },
        },
    )

    options = await search_mentions(definition, query="login", limit=5)
    hydrated = await hydrate_mention_context(definition, ref_id="ck1.opaque-case-reference")
    hover = await provider.hover(definition, ref_id="ck1.opaque-case-reference")

    assert [item.slug for item in data_objects] == ["cases"]
    assert data_objects[0].primary_key_fields == ["tenant_id", "case_id"]
    assert [option["id"] for option in options] == ["ck1.opaque-case-reference"]
    assert options[0]["name"] == "Login broken"
    assert options[0]["subtitle"] == long_hover_value
    assert options[0]["hover"] == {
        "fields": [
            {"label": long_hover_label[:80], "value": long_hover_value[:240]},
            {"label": "Description", "value": "Customer cannot sign in."},
        ]
    }
    assert hydrated is not None
    assert "Login broken" in hydrated["content"]
    assert "Customer cannot sign in." not in hydrated["content"]
    # Hover reads the same configured fields live, with labels from the catalog
    # rather than anything persisted alongside the mention.
    assert hover is not None
    assert [(field.label, field.value) for field in hover.fields] == [
        (long_hover_label[:80], long_hover_value[:240]),
        ("Description", "Customer cannot sign in."),
    ]
    assert calls == [
        ("ListMentionDataObjectCatalog", {}),
        (
            "SearchMentionDataObject",
            {
                "input": {
                    "schemaSlug": "cases",
                    "query": "login",
                    "searchFields": ["subject", "case_number"],
                    "fields": ["subject", "status", "description", "case_number"],
                    "limit": 5,
                    "filters": {
                        "join": "and",
                        "filters": [{"field": "status", "operator": "not_equals", "value": "Closed"}],
                    },
                }
            },
        ),
        (
            "HydrateMentionDataObject",
            {
                "input": {
                    "schemaSlug": "cases",
                    "recordId": "ck1.opaque-case-reference",
                    "fields": ["subject", "case_number", "status"],
                }
            },
        ),
        # Hover asks for exactly the configured fields, then the catalog for
        # their labels. Two calls, paid only when someone hovers a badge — which
        # is why this is not folded into the resolve path that renders them all.
        (
            "HoverMentionDataObject",
            {
                "input": {
                    "schemaSlug": "cases",
                    "recordId": "ck1.opaque-case-reference",
                    "fields": ["status", "description"],
                }
            },
        ),
        ("ListMentionDataObjectCatalog", {}),
    ]


@pytest.mark.parametrize(
    ("field_descriptors", "error_pattern"),
    [
        (
            [
                {
                    "id": "subject",
                    "label": "Subject",
                    "dataType": "string",
                    "searchable": True,
                    "filterable": True,
                    "isPrimaryKey": False,
                }
            ],
            "missing selected fields: 'status'",
        ),
        (
            [
                {
                    "id": "subject",
                    "label": "Subject",
                    "dataType": "string",
                    "searchable": "yes",
                    "filterable": True,
                    "isPrimaryKey": False,
                }
            ],
            "searchDataObjectRecords.fields\\[0\\].searchable.*boolean",
        ),
    ],
)
@pytest.mark.asyncio
async def test_syncly_data_object_search_rejects_malformed_same_response_field_descriptors(
    monkeypatch,
    field_descriptors,
    error_pattern,
):
    _load_syncly_mention_pack()
    calls: list[str] = []

    async def fake_execute_graphql(operation_name, _query, _variables, **_kwargs):
        calls.append(operation_name)
        return {"searchDataObjectRecords": {"fields": field_descriptors, "data": []}}

    monkeypatch.setattr(
        "content_packs.syncly.mentions.data_object_provider.execute_graphql",
        fake_execute_graphql,
    )
    provider = get_provider("syncly_data_object")
    definition = MentionDefinition(
        id="9f07e681-ae50-4719-96bc-92ddc08723e8",
        key="support_case",
        label="Support case",
        provider_key="syncly_data_object",
        source_config={
            "schema_slug": "cases",
            "label_field": "subject",
            "hover_fields": ["status"],
            "search_fields": ["subject"],
            "context_fields": ["subject"],
        },
    )

    with pytest.raises(MentionProviderError, match=error_pattern):
        await provider.search(definition, query="login", limit=5)

    assert calls == ["SearchMentionDataObject"]


@pytest.mark.asyncio
async def test_syncly_data_object_provider_validates_saved_mapping_against_live_catalog(monkeypatch):
    _load_syncly_mention_pack()
    provider = get_provider("syncly_data_object")

    async def list_data_objects():
        return [
            MentionDataObject.model_validate(
                {
                    "slug": "cases",
                    "name": "Cases",
                    "object_type": "managed",
                    "mention_supported": True,
                    "mention_unsupported_reason_code": None,
                    "mention_unsupported_reason": None,
                    "primary_key_fields": ["case_id"],
                    "warnings": [],
                    "fields": [
                        {
                            "id": "case_id",
                            "label": "Case ID",
                            "data_type": "string",
                            "searchable": True,
                            "filterable": True,
                            "is_primary_key": True,
                            "mention_supported": True,
                            "mention_unsupported_reason_code": None,
                            "mention_unsupported_reason": None,
                        },
                        {
                            "id": "subject",
                            "label": "Subject",
                            "data_type": "string",
                            "searchable": True,
                            "filterable": True,
                            "is_primary_key": False,
                            "mention_supported": True,
                            "mention_unsupported_reason_code": None,
                            "mention_unsupported_reason": None,
                        },
                        {
                            "id": "metadata",
                            "label": "Metadata",
                            "data_type": "json",
                            "searchable": False,
                            "filterable": False,
                            "is_primary_key": False,
                            "mention_supported": True,
                            "mention_unsupported_reason_code": None,
                            "mention_unsupported_reason": None,
                        },
                        {
                            "id": "opaque_value",
                            "label": "Opaque value",
                            "data_type": "unknown",
                            "searchable": False,
                            "filterable": False,
                            "is_primary_key": False,
                            "mention_supported": True,
                            "mention_unsupported_reason_code": None,
                            "mention_unsupported_reason": None,
                        },
                    ],
                }
            )
        ]

    monkeypatch.setattr(provider, "list_data_objects", list_data_objects)
    valid_config = {
        "schema_slug": "cases",
        "label_field": "subject",
        "hover_fields": ["subject"],
        "search_fields": ["subject"],
        "context_fields": ["case_id", "subject"],
        "filters": {"join": "and", "filters": [{"field": "case_id", "operator": "equals", "value": "1"}]},
    }

    await provider.validate_configurable_source_available(valid_config)

    with pytest.raises(MentionProviderError, match="unsupported fields"):
        await provider.validate_configurable_source_available({**valid_config, "search_fields": ["missing"]})

    with pytest.raises(MentionProviderError, match="filters contains unsupported fields"):
        await provider.validate_configurable_source_available(
            {
                **valid_config,
                "filters": {"join": "and", "filters": [{"field": "missing", "operator": "equals", "value": "1"}]},
            }
        )

    for role in ("subtitle_fields", "hover_fields"):
        for field_id in ("metadata", "opaque_value"):
            with pytest.raises(MentionProviderError, match=rf"{role} cannot select JSON or unknown fields"):
                await provider.validate_configurable_source_available(
                    {
                        **valid_config,
                        role: [field_id],
                    }
                )


@pytest.mark.asyncio
async def test_syncly_data_object_provider_preserves_unsupported_catalog_reasons(monkeypatch):
    _load_syncly_mention_pack()
    provider = get_provider("syncly_data_object")

    async def list_data_objects():
        return [
            MentionDataObject.model_validate(
                {
                    "slug": "accounts",
                    "name": "Accounts",
                    "object_type": "managed",
                    "mention_supported": True,
                    "mention_unsupported_reason_code": None,
                    "mention_unsupported_reason": None,
                    "primary_key_fields": ["account_id"],
                    "warnings": [],
                    "fields": [
                        {
                            "id": "account_id",
                            "label": "Account ID",
                            "data_type": "string",
                            "searchable": True,
                            "filterable": True,
                            "is_primary_key": True,
                            "mention_supported": True,
                            "mention_unsupported_reason_code": None,
                            "mention_unsupported_reason": None,
                        },
                        {
                            "id": "scaled_score",
                            "label": "Scaled Score",
                            "data_type": "number",
                            "searchable": False,
                            "filterable": False,
                            "is_primary_key": False,
                            "mention_supported": False,
                            "mention_unsupported_reason_code": "derived_field_resolver_required",
                            "mention_unsupported_reason": "Derived fields need a record-value resolver.",
                        },
                    ],
                }
            )
        ]

    monkeypatch.setattr(provider, "list_data_objects", list_data_objects)

    with pytest.raises(MentionProviderError, match="Derived fields need a record-value resolver"):
        await provider.validate_configurable_source_available(
            {
                "schema_slug": "accounts",
                "label_field": "account_id",
                "hover_fields": ["scaled_score"],
                "search_fields": ["account_id"],
                "context_fields": ["account_id"],
            }
        )


@pytest.mark.asyncio
async def test_syncly_data_object_provider_keeps_unsafe_ids_for_unsupported_catalog_fields(monkeypatch):
    _load_syncly_mention_pack()
    provider = get_provider("syncly_data_object")

    async def fake_execute_graphql(operation_name, _query, _variables, **_kwargs):
        assert operation_name == "ListMentionDataObjectCatalog"
        return {
            "dataObjectMentionCatalog": [
                {
                    "slug": "orders",
                    "name": "Orders",
                    "objectType": "managed",
                    "mentionSupported": True,
                    "mentionUnsupportedReasonCode": None,
                    "mentionUnsupportedReason": None,
                    "primaryKeyFields": ["order_id"],
                    "fields": [
                        {
                            "id": "order_id",
                            "label": "Order ID",
                            "dataType": "string",
                            "searchable": True,
                            "filterable": True,
                            "isPrimaryKey": True,
                            "mentionSupported": True,
                            "mentionUnsupportedReasonCode": None,
                            "mentionUnsupportedReason": None,
                        },
                        {
                            "id": "orders.scaled_total",
                            "label": "Scaled total",
                            "dataType": "number",
                            "searchable": False,
                            "filterable": False,
                            "isPrimaryKey": False,
                            "mentionSupported": False,
                            "mentionUnsupportedReasonCode": "physical_column_required",
                            "mentionUnsupportedReason": "A SQL-safe physical column is required.",
                        },
                    ],
                    "warnings": [],
                },
                {
                    "slug": "reservations",
                    "name": "Reservations",
                    "objectType": "managed",
                    "mentionSupported": False,
                    "mentionUnsupportedReasonCode": "primary_key_required",
                    "mentionUnsupportedReason": "A stable primary key is required.",
                    "primaryKeyFields": [],
                    "fields": [
                        {
                            "id": "reservation.total",
                            "label": "Reservation total",
                            "dataType": "number",
                            "searchable": False,
                            "filterable": False,
                            "isPrimaryKey": False,
                            "mentionSupported": False,
                            "mentionUnsupportedReasonCode": "physical_column_required",
                            "mentionUnsupportedReason": "A SQL-safe physical column is required.",
                        }
                    ],
                    "warnings": [],
                },
            ]
        }

    monkeypatch.setattr(
        "content_packs.syncly.mentions.data_object_provider.execute_graphql",
        fake_execute_graphql,
    )

    catalog = await provider.list_data_objects()

    assert [item.slug for item in catalog] == ["orders", "reservations"]
    assert [field.id for field in catalog[0].fields] == ["order_id", "orders.scaled_total"]
    assert catalog[0].fields[1].mention_supported is False
    assert catalog[1].mention_supported is False
    assert [field.id for field in catalog[1].fields] == ["reservation.total"]

    with pytest.raises(ValueError, match="supported data objects require at least one field"):
        MentionDataObject.model_validate(
            {
                "slug": "orders",
                "name": "Orders",
                "object_type": "managed",
                "mention_supported": True,
                "primary_key_fields": ["order_id"],
                "fields": [],
            }
        )


@pytest.mark.asyncio
async def test_data_object_catalog_route_preserves_unsupported_diagnostics(monkeypatch):
    catalog = _data_object_route_catalog()

    async def allow_admin(_current_user):
        return None

    async def bind_context(**_kwargs):
        return None

    monkeypatch.setattr(mention_types_endpoint, "_require_mention_type_admin", allow_admin)
    monkeypatch.setattr(mention_types_endpoint, "set_request_tool_context", bind_context)
    monkeypatch.setattr(mention_types_endpoint, "is_mention_provider_registered", lambda _provider_key: True)
    monkeypatch.setattr(
        mention_types_endpoint,
        "_get_syncly_data_object_provider",
        lambda: SimpleNamespace(list_data_objects=lambda: _async_value(catalog)),
    )

    result = await get_mention_data_object_catalog(SimpleNamespace(), None)

    assert [item.slug for item in result] == ["orders", "reservations"]
    assert result[0].fields[1].mention_unsupported_reason_code == "derived_field_resolver_required"
    assert "primary_key_field" not in result[0].model_dump(mode="json")
    assert result[1].mention_unsupported_reason_code == "primary_key_required"
    assert result[1].fields == []


@pytest.mark.asyncio
async def test_data_object_routes_report_missing_optional_provider_without_claiming_selectability(monkeypatch):
    log_calls: list[tuple[str, str | None, dict | None]] = []

    async def allow_admin(_current_user):
        return None

    async def bind_context(**_kwargs):
        return None

    def missing_provider():
        raise MentionProviderError("provider is not registered")

    def capture_warning(message, *, event=None, data=None):
        log_calls.append((message, event, data))

    monkeypatch.setattr(mention_types_endpoint, "_require_mention_type_admin", allow_admin)
    monkeypatch.setattr(mention_types_endpoint, "set_request_tool_context", bind_context)
    monkeypatch.setattr(
        mention_types_endpoint,
        "_get_syncly_data_object_provider",
        missing_provider,
    )
    monkeypatch.setattr(mention_types_endpoint, "is_mention_provider_registered", lambda _provider_key: False)
    monkeypatch.setattr(mention_types_endpoint.logger, "warning", capture_warning)

    catalog = await get_mention_data_object_catalog(SimpleNamespace(), None)
    selectable = await get_mention_data_objects(SimpleNamespace(), None)

    assert [item.model_dump(mode="json") for item in catalog] == [
        {
            "slug": "_syncly_data_object_provider",
            "name": "Syncly data-object provider",
            "object_type": "managed",
            "mention_supported": False,
            "mention_unsupported_reason_code": "provider_not_registered",
            "mention_unsupported_reason": (
                "The Syncly data-object mention provider is not registered in this deployment. "
                "Enable the Syncly content pack only when its GraphQL companion is available."
            ),
            "primary_key_fields": [],
            "fields": [],
            "warnings": [],
        }
    ]
    assert selectable == []
    assert len(log_calls) == 2
    assert {call[1] for call in log_calls} == {"mention.data_object_catalog.unavailable"}
    assert {call[2]["reason_code"] for call in log_calls if call[2] is not None} == {"provider_not_registered"}


@pytest.mark.asyncio
async def test_data_object_catalog_reports_redacted_provider_runtime_error(monkeypatch):
    async def allow_admin(_current_user):
        return None

    async def bind_context(**_kwargs):
        return None

    async def fail_catalog():
        raise MentionProviderError("GraphQL failed with authorization: Bearer super-secret-token-value")

    monkeypatch.setattr(mention_types_endpoint, "_require_mention_type_admin", allow_admin)
    monkeypatch.setattr(mention_types_endpoint, "set_request_tool_context", bind_context)
    monkeypatch.setattr(mention_types_endpoint, "is_mention_provider_registered", lambda _provider_key: True)
    monkeypatch.setattr(
        mention_types_endpoint,
        "_get_syncly_data_object_provider",
        lambda: SimpleNamespace(list_data_objects=fail_catalog),
    )
    monkeypatch.setattr(mention_types_endpoint.logger, "warning", lambda *_args, **_kwargs: None)

    result = await get_mention_data_object_catalog(SimpleNamespace(), None)

    assert len(result) == 1
    assert result[0].mention_supported is False
    assert result[0].mention_unsupported_reason_code == "provider_runtime_error"
    assert result[0].mention_unsupported_reason == (
        "The Syncly data-object catalog request failed: GraphQL failed with authorization: [REDACTED]"
    )
    assert "super-secret-token-value" not in result[0].mention_unsupported_reason


@pytest.mark.asyncio
async def test_data_object_catalog_distinguishes_invalid_registered_provider(monkeypatch):
    async def allow_admin(_current_user):
        return None

    async def bind_context(**_kwargs):
        return None

    def invalid_provider():
        raise MentionProviderError("Registered provider has an incompatible implementation.")

    monkeypatch.setattr(mention_types_endpoint, "_require_mention_type_admin", allow_admin)
    monkeypatch.setattr(mention_types_endpoint, "set_request_tool_context", bind_context)
    monkeypatch.setattr(mention_types_endpoint, "is_mention_provider_registered", lambda _provider_key: True)
    monkeypatch.setattr(mention_types_endpoint, "_get_syncly_data_object_provider", invalid_provider)
    monkeypatch.setattr(mention_types_endpoint.logger, "warning", lambda *_args, **_kwargs: None)

    result = await get_mention_data_object_catalog(SimpleNamespace(), None)

    assert len(result) == 1
    assert result[0].mention_unsupported_reason_code == "provider_contract_error"
    assert result[0].mention_unsupported_reason == (
        "The registered Syncly data-object mention provider is invalid: "
        "Registered provider has an incompatible implementation."
    )


@pytest.mark.asyncio
async def test_legacy_data_object_route_returns_only_selectable_objects_and_fields(monkeypatch):
    catalog = [
        *_data_object_route_catalog(),
        _data_object_with_unavailable_primary_key("broken_primary_key", include_supported_field=True),
        _data_object_with_unavailable_primary_key("no_supported_fields", include_supported_field=False),
    ]

    async def allow_admin(_current_user):
        return None

    async def bind_context(**_kwargs):
        return None

    monkeypatch.setattr(mention_types_endpoint, "_require_mention_type_admin", allow_admin)
    monkeypatch.setattr(mention_types_endpoint, "set_request_tool_context", bind_context)
    monkeypatch.setattr(mention_types_endpoint, "is_mention_provider_registered", lambda _provider_key: True)
    monkeypatch.setattr(
        mention_types_endpoint,
        "_get_syncly_data_object_provider",
        lambda: SimpleNamespace(list_data_objects=lambda: _async_value(catalog)),
    )

    result = await get_mention_data_objects(SimpleNamespace(), None)

    assert [item.slug for item in result] == ["orders"]
    assert result[0].primary_key_field == "order_id"
    assert result[0].primary_key_fields == ["order_id"]
    assert [field.id for field in result[0].fields] == ["order_id"]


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

    async def require_admin(principal):
        assert principal is current_user

    async def set_context(**kwargs):
        assert kwargs == {"current_user": current_user, "credentials": None}

    async def search(definition, **kwargs):
        assert definition.provider_key == "syncly_data_object"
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

    monkeypatch.setattr("app.endpoints.mention_types._require_mention_type_admin", require_admin)
    monkeypatch.setattr("app.endpoints.mention_types.set_request_tool_context", set_context)
    monkeypatch.setattr("app.endpoints.mention_types.search_mentions", search)
    monkeypatch.setattr("app.endpoints.mention_types.hydrate_mention_context", hydrate)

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

    async def require_admin(principal):
        assert principal is current_user

    async def set_context(**kwargs):
        _ = kwargs

    async def search(*args, **kwargs):
        _ = (args, kwargs)
        raise MentionProviderError("search_fields contains unsupported field 'missing'")

    monkeypatch.setattr("app.endpoints.mention_types._require_mention_type_admin", require_admin)
    monkeypatch.setattr("app.endpoints.mention_types.set_request_tool_context", set_context)
    monkeypatch.setattr("app.endpoints.mention_types.search_mentions", search)

    with pytest.raises(HTTPException) as exc_info:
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

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "search_fields contains unsupported field 'missing'"


@pytest.mark.asyncio
async def test_preview_data_object_mention_requires_tenant_admin(monkeypatch):
    current_user = SimpleNamespace(tenant_name="acme", user_id="auth0|member")

    async def reject_non_admin(principal):
        assert principal is current_user
        raise HTTPException(status_code=403, detail="Tenant admin permission required for mention type changes.")

    async def unexpected_context_setup(**kwargs):
        raise AssertionError(f"request context should not be set for a non-admin: {kwargs}")

    monkeypatch.setattr("app.endpoints.mention_types._require_mention_type_admin", reject_non_admin)
    monkeypatch.setattr("app.endpoints.mention_types.set_request_tool_context", unexpected_context_setup)

    with pytest.raises(HTTPException) as exc_info:
        await preview_mention_data_object(
            MentionDataObjectPreviewRequest(
                mention_key="support_case",
                source_config={
                    "schema_slug": "cases",
                    "label_field": "subject",
                    "search_fields": ["subject"],
                    "context_fields": ["subject"],
                },
            ),
            current_user,
            None,
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Tenant admin permission required for mention type changes."


@pytest.mark.asyncio
async def test_agent_mention_manifest_uses_configured_keys_in_order():
    _load_syncly_mention_pack()
    agent = SimpleNamespace(config=SimpleNamespace(metadata={"mention_type_keys": ["account", "support_ticket"]}))

    definitions = await _list_agent_mention_types(_ListMentionDb(), agent)

    assert [definition.key for definition in definitions] == ["account", "support_ticket"]


@pytest.mark.asyncio
async def test_agent_mention_manifest_filters_tenant_disabled_system_and_custom_mentions():
    _load_syncly_mention_pack()
    agent = SimpleNamespace(config=SimpleNamespace(metadata={"mention_type_keys": ["account", "support_ticket"]}))

    definitions = await _list_agent_mention_types(
        _ListMentionDb({"account": False, "support_ticket": False}),
        agent,
    )

    assert definitions == []


@pytest.mark.asyncio
async def test_agent_mention_manifest_excludes_mentions_for_disconnected_integrations(monkeypatch):
    _load_syncly_mention_pack()
    agent = SimpleNamespace(
        config=SimpleNamespace(metadata={"mention_type_keys": ["public_channel", "support_ticket"]})
    )

    async def disconnected_slack(integration_id):
        assert integration_id == "slack_agent"
        return SimpleNamespace(configured=False, reason="Slack integration is not configured.")

    monkeypatch.setattr("framework.mentions.providers.get_integration_availability", disconnected_slack)

    definitions = await _list_agent_mention_types(_ListMentionDb(), agent)

    assert [definition.key for definition in definitions] == ["support_ticket"]


@pytest.mark.asyncio
async def test_agent_mention_manifest_binds_request_context_before_availability_filter(monkeypatch):
    current_user = SimpleNamespace(tenant_name="tenant-a", user_id="auth0|user")
    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials="shared-token")
    context_calls: list[dict[str, object]] = []

    async def set_context(**kwargs):
        context_calls.append(kwargs)

    async def return_object(*_args):
        return object()

    async def list_agent_mention_types(*_args):
        assert context_calls == [{"current_user": current_user, "credentials": credentials}]
        return []

    monkeypatch.setattr("app.endpoints.mention_types.set_request_tool_context", set_context)
    monkeypatch.setattr("app.endpoints.mention_types.get_agent_by_id", return_object)
    monkeypatch.setattr("app.endpoints.mention_types.get_database", return_object)
    monkeypatch.setattr("app.endpoints.mention_types._list_agent_mention_types", list_agent_mention_types)

    response = await get_agent_mention_manifest("agent-1", current_user, credentials)

    assert response["agent_id"] == "agent-1"
    assert response["mention_types"] == []


@pytest.mark.asyncio
async def test_update_mention_type_availability_accepts_system_mentions(monkeypatch: pytest.MonkeyPatch):
    _load_syncly_mention_pack()
    availability: dict[str, bool] = {}
    set_calls: list[tuple[str, bool]] = []

    class _AvailabilityDb:
        async def get_db_mention_type_availability(self, mention_type_key: str):
            return availability.get(mention_type_key)

        async def set_db_mention_type_enabled(self, mention_type_key: str, enabled: bool):
            set_calls.append((mention_type_key, enabled))
            availability[mention_type_key] = enabled

    async def _get_database():
        return _AvailabilityDb()

    async def _require_admin(_current_user):
        return None

    monkeypatch.setattr("app.endpoints.mention_types.get_database", _get_database)
    monkeypatch.setattr("app.endpoints.mention_types._require_mention_type_admin", _require_admin)
    monkeypatch.setattr("app.endpoints.mention_types.invalidate_tenant_prompt_block_cache", lambda _tenant: None)

    response = await update_mention_type_availability(
        MentionTypeAvailabilityUpdate(enabled=False),
        id_or_key="system:account",
        current_user=SimpleNamespace(tenant_name="tenant-a"),
    )

    assert set_calls == [("account", False)]
    assert response is None
    definition = await get_mention_type(_AvailabilityDb(), "system:account")
    assert definition is not None
    assert definition.is_enabled is False


@pytest.mark.asyncio
async def test_delete_guard_blocks_mention_type_assigned_to_agents():
    definition = MentionDefinition(
        id="9f07e681-ae50-4719-96bc-92ddc08723e8",
        key="support_ticket",
        label="Support ticket",
        provider_key="static",
    )

    with pytest.raises(HTTPException) as exc_info:
        await _guard_unreferenced_definition(
            _MentionReferenceDb([{"id": "agent-1", "name": "Support Agent"}]),
            definition,
        )

    assert exc_info.value.status_code == 409
    assert "Support Agent" in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_delete_guard_allows_unreferenced_mention_type():
    definition = MentionDefinition(
        id="9f07e681-ae50-4719-96bc-92ddc08723e8",
        key="support_ticket",
        label="Support ticket",
        provider_key="static",
    )

    await _guard_unreferenced_definition(_MentionReferenceDb([]), definition)


def test_mention_type_validation_rejects_unknown_provider():
    request = MentionTypeCreateRequest(
        key="support_ticket",
        label="Support ticket",
        provider_key="missing_provider",
    )

    with pytest.raises(HTTPException) as exc_info:
        _validate_definition_payload(request)

    assert exc_info.value.status_code == 400
    assert "not registered" in str(exc_info.value.detail)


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

    with pytest.raises(HTTPException) as exc_info:
        _validate_definition_payload(
            MentionTypeUpdateRequest(source_config={"options": [{"id": " TICK-1", "name": "Login broken"}]}),
            existing_definition=existing,
        )

    assert exc_info.value.status_code == 400
    assert "options[0].id" in str(exc_info.value.detail)


def test_mention_definition_rejects_repaired_structured_values():
    with pytest.raises(ValueError):
        MentionDefinition(id="preview", key="Support_Ticket", label="Support ticket", provider_key="static")

    with pytest.raises(ValueError):
        MentionDefinition(id="preview", key="support_ticket", label="Support ticket", provider_key=" static")

    with pytest.raises(ValueError, match="leading or trailing whitespace"):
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
        key="support_ticket",
        label="Support ticket",
    )

    assert request.icon == "keyword-tag"


def test_mention_type_create_rejects_availability_field():
    with pytest.raises(ValueError, match="is_enabled"):
        MentionTypeCreateRequest.model_validate(
            {"key": "support_ticket", "label": "Support ticket", "is_enabled": False}
        )


def test_mention_type_availability_rejects_extra_fields():
    with pytest.raises(ValueError, match="unexpected"):
        MentionTypeAvailabilityUpdate.model_validate({"enabled": False, "unexpected": True})


def test_mention_type_validation_rejects_invalid_static_options():
    request = MentionTypeCreateRequest(
        key="support_ticket",
        label="Support ticket",
        source_config={"options": [{"id": " TICK-1", "name": "Login broken"}]},
    )

    with pytest.raises(HTTPException) as exc_info:
        _validate_definition_payload(request)

    assert exc_info.value.status_code == 400
    assert "options[0].id" in str(exc_info.value.detail)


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


def test_builtin_mention_display_and_drawer_configs_are_structured():
    _load_syncly_mention_pack()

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


def test_agent_config_update_tracks_explicit_null_mention_type_keys():
    update = AgentConfigUpdate(mention_type_keys=None)

    assert "mention_type_keys" in update.model_fields_set


@pytest.mark.asyncio
async def test_agent_config_mention_type_keys_must_exist():
    _load_syncly_mention_pack()

    await _validate_agent_mention_type_keys(_ListMentionDb(), ["account", "support_ticket"])

    with pytest.raises(HTTPException) as exc_info:
        await _validate_agent_mention_type_keys(_ListMentionDb(), ["account", "missing_ticket"])

    assert exc_info.value.status_code == 422
    assert "missing_ticket" in str(exc_info.value.detail)


def test_mention_type_validation_rejects_placeholder_provider_for_custom_types():
    _load_syncly_mention_pack()

    request = MentionTypeCreateRequest(
        key="support_ticket",
        label="Support ticket",
        provider_key="crm",
    )

    with pytest.raises(HTTPException) as exc_info:
        _validate_definition_payload(request)

    assert exc_info.value.status_code == 400
    assert "not available for tenant-configured mention types" in str(exc_info.value.detail)


def test_mention_type_validation_rejects_invalid_data_object_config():
    _load_syncly_mention_pack()
    request = MentionTypeCreateRequest(
        key="support_case",
        label="Support case",
        provider_key="syncly_data_object",
        source_config={
            "schema_slug": "cases",
            "label_field": "subject",
            "search_fields": ["subject", "subject"],
            "context_fields": ["subject"],
            "unsupported": True,
        },
    )

    with pytest.raises(HTTPException) as exc_info:
        _validate_definition_payload(request)

    assert exc_info.value.status_code == 400
    assert "duplicate field ids" in str(exc_info.value.detail)
    assert "unsupported" in str(exc_info.value.detail)


def test_standalone_agentflow_has_generic_mention_providers():
    assert get_provider("static").custom_config_available is True
    assert get_provider("http").custom_config_available is False
    assert get_provider("knowledge_base").custom_config_available is False
    assert get_provider("file").custom_config_available is False


def test_mention_discovery_logs_unregistered_required_provider(monkeypatch):
    definition = MentionDefinition(
        id="system:support_ticket",
        key="support_ticket",
        label="Support ticket",
        provider_key="missing_provider",
    )
    log_calls: list[tuple[str, str | None, dict | None]] = []

    monkeypatch.setattr(mention_defaults, "_DEFINITIONS", {definition.key: definition})
    monkeypatch.setattr(
        "framework.mentions.providers.is_mention_provider_registered",
        lambda provider_key: provider_key != "missing_provider",
    )
    monkeypatch.setattr(
        mention_defaults.logger,
        "warning",
        lambda message, *, event=None, data=None: log_calls.append((message, event, data)),
    )

    mention_defaults._validate_registered_provider_references(strict=False)

    assert log_calls == [
        (
            "Mention definitions reference unregistered required providers: missing_provider: support_ticket",
            "mention.discovery.provider_missing",
            {"missing_providers": {"missing_provider": ["support_ticket"]}},
        )
    ]


def test_strict_mention_discovery_rejects_unregistered_required_provider(monkeypatch):
    definition = MentionDefinition(
        id="system:support_ticket",
        key="support_ticket",
        label="Support ticket",
        provider_key="missing_provider",
    )

    monkeypatch.setattr(mention_defaults, "_DEFINITIONS", {definition.key: definition})
    monkeypatch.setattr(
        "framework.mentions.providers.is_mention_provider_registered",
        lambda provider_key: provider_key != "missing_provider",
    )

    with pytest.raises(
        ValueError,
        match="unregistered required providers: missing_provider: support_ticket",
    ):
        mention_defaults._validate_registered_provider_references(strict=True)


@pytest.mark.asyncio
async def test_resolve_endpoint_returns_live_names_and_marks_missing_entities(monkeypatch):
    """Badge resolution is identity-only and never echoes an id back as a name."""
    from app.endpoints.mention_types import MentionResolveRef, MentionResolveRequest, resolve_mentions

    class _Provider(MentionSearchProvider):
        key = "knowledge_base"
        label = "Knowledge bases"
        description = ""

        async def hydrate(self, definition, *, ref_id, ref=None):
            _ = (definition, ref)
            if ref_id == "kb-live":
                return MentionHydrationResult(id=ref_id, name="Renamed Playbook")
            return None

    monkeypatch.setattr("app.endpoints.mention_types.get_provider", lambda _key: _Provider())
    monkeypatch.setattr("app.endpoints.mention_types.get_database", _fake_get_database())
    monkeypatch.setattr("app.endpoints.mention_types.set_request_tool_context", lambda *_args: None)

    response = await resolve_mentions(
        MentionResolveRequest(
            refs=[
                MentionResolveRef(type="knowledge_base", id="kb-live"),
                MentionResolveRef(type="knowledge_base", id="kb-deleted"),
                MentionResolveRef(type="knowledge_base", id="kb-live"),
            ]
        ),
        SimpleNamespace(user_id="u1", is_tenant_admin=True),
        None,
    )

    # Duplicate refs collapse to one lookup.
    assert [(r.id, r.status, r.name) for r in response.results] == [
        ("kb-live", "resolved", "Renamed Playbook"),
        ("kb-deleted", "unavailable", None),
    ]


@pytest.mark.asyncio
async def test_resolve_endpoint_reports_unavailable_when_a_provider_cannot_hydrate(monkeypatch):
    """A provider without hydration must not fail the whole batch or invent a name."""
    from app.endpoints.mention_types import MentionResolveRef, MentionResolveRequest, resolve_mentions

    class _NoHydrate(MentionSearchProvider):
        key = "knowledge_base"
        label = "Knowledge bases"
        description = ""

    monkeypatch.setattr("app.endpoints.mention_types.get_provider", lambda _key: _NoHydrate())
    monkeypatch.setattr("app.endpoints.mention_types.get_database", _fake_get_database())
    monkeypatch.setattr("app.endpoints.mention_types.set_request_tool_context", lambda *_args: None)

    response = await resolve_mentions(
        MentionResolveRequest(refs=[MentionResolveRef(type="knowledge_base", id="kb-1")]),
        SimpleNamespace(user_id="u1", is_tenant_admin=True),
        None,
    )

    assert response.results[0].status == "unavailable"
    assert response.results[0].name is None


@pytest.mark.asyncio
async def test_resolve_endpoint_returns_drawer_behavior_from_the_current_definition(monkeypatch):
    """Click behavior follows the mention type today, not what the tag was written with.

    The request carries only ``type`` and ``id``, so a tenant retargeting a
    drawer applies to transcripts that were already persisted.
    """
    from app.endpoints.mention_types import MentionResolveRef, MentionResolveRequest, resolve_mentions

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

    async def _get_mention_type(_db, _key):
        return definition

    monkeypatch.setattr("app.endpoints.mention_types.get_mention_type", _get_mention_type)
    monkeypatch.setattr("app.endpoints.mention_types.get_provider", lambda _key: _Provider())
    monkeypatch.setattr("app.endpoints.mention_types.get_database", _fake_get_database())
    monkeypatch.setattr("app.endpoints.mention_types.set_request_tool_context", lambda *_args: None)

    response = await resolve_mentions(
        MentionResolveRequest(refs=[MentionResolveRef(type="support_ticket", id="T-1")]),
        SimpleNamespace(user_id="u1", is_tenant_admin=True),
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
    from app.endpoints.mention_types import MentionResolveRef, MentionResolveRequest, resolve_mentions

    class _Provider(MentionSearchProvider):
        key = "knowledge_base"
        label = "Knowledge bases"
        description = ""

        async def hydrate(self, definition, *, ref_id, ref=None):
            _ = (definition, ref_id, ref)
            return None

    monkeypatch.setattr("app.endpoints.mention_types.get_provider", lambda _key: _Provider())
    monkeypatch.setattr("app.endpoints.mention_types.get_database", _fake_get_database())
    monkeypatch.setattr("app.endpoints.mention_types.set_request_tool_context", lambda *_args: None)

    response = await resolve_mentions(
        MentionResolveRequest(refs=[MentionResolveRef(type="knowledge_base", id="kb-gone")]),
        SimpleNamespace(user_id="u1", is_tenant_admin=True),
        None,
    )

    assert response.results[0].status == "unavailable"
    assert response.results[0].drawer is None


@pytest.mark.asyncio
async def test_file_mention_hydrates_to_its_current_name(monkeypatch):
    """A file badge shows what the file is called now, resolved from its id."""
    from framework.mentions.core_providers import FileMentionProvider

    definition = MentionDefinition(id="system:file", key="file", label="File", provider_key="file")

    async def _metadata(file_id, tenant=None):
        _ = tenant
        assert file_id == "file-1"
        # Deliberately different from any name a caller could have supplied.
        return {"file_id": file_id, "original_name": "Renewal terms (final).pdf", "file_type": "pdf"}

    monkeypatch.setattr("framework.mentions.core_providers.get_attachment_metadata", _metadata)
    monkeypatch.setattr("framework.mentions.core_providers.get_tenant_context", lambda: ("t1", "u1"))
    monkeypatch.setattr("framework.mentions.core_providers.get_is_tenant_admin", lambda: True)

    result = await FileMentionProvider().hydrate(definition, ref_id="file-1")

    assert result is not None
    assert result.name == "Renewal terms (final).pdf"


@pytest.mark.asyncio
async def test_file_mention_stays_unresolved_when_the_caller_cannot_see_it(monkeypatch):
    """Visibility is re-checked on resolve, so a file the caller lost access to reads as gone."""
    from framework.mentions.core_providers import FileMentionProvider

    definition = MentionDefinition(id="system:file", key="file", label="File", provider_key="file")

    async def _metadata(file_id, tenant=None):
        _ = tenant
        return {"file_id": file_id, "original_name": "Someone else's upload.pdf", "conversation_id": "c-9"}

    async def _deny(conversation_id, user_id):
        _ = (conversation_id, user_id)
        raise HTTPException(status_code=403, detail="no access")

    monkeypatch.setattr("framework.mentions.core_providers.get_attachment_metadata", _metadata)
    monkeypatch.setattr("framework.mentions.core_providers.get_tenant_context", lambda: ("t1", "u1"))
    monkeypatch.setattr("framework.mentions.core_providers.get_is_tenant_admin", lambda: False)
    monkeypatch.setattr("framework.mentions.core_providers.require_conversation_access", _deny)

    assert await FileMentionProvider().hydrate(definition, ref_id="file-1") is None


@pytest.mark.asyncio
async def test_every_builtin_mention_type_can_hydrate():
    """A type whose provider cannot hydrate renders every one of its badges unavailable."""
    from framework.mentions.defaults import get_builtin_mention_definitions
    from framework.mentions.providers import MentionSearchProvider, get_provider

    missing = [
        definition.key
        for definition in get_builtin_mention_definitions()
        if type(get_provider(definition.provider_key)).hydrate is MentionSearchProvider.hydrate
    ]
    assert missing == []


@pytest.mark.asyncio
async def test_hover_endpoint_returns_configured_rows_with_live_labels(monkeypatch):
    """Hover rows are read live, so a renamed field updates old transcripts."""
    from app.endpoints.mention_types import MentionResolveRef, mention_hover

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

    monkeypatch.setattr("app.endpoints.mention_types.get_mention_type", _get_mention_type)
    monkeypatch.setattr("app.endpoints.mention_types.get_provider", lambda _key: _Provider())
    monkeypatch.setattr("app.endpoints.mention_types.get_database", _fake_get_database())
    monkeypatch.setattr("app.endpoints.mention_types.set_request_tool_context", lambda *_args: None)

    response = await mention_hover(
        MentionResolveRef(type="ticket", id="TICK-1"),
        SimpleNamespace(user_id="u1", is_tenant_admin=True),
        None,
    )

    assert [(field.label, field.value) for field in response.fields] == [("Status", "Escalated")]


@pytest.mark.asyncio
async def test_hover_endpoint_is_empty_for_a_type_with_no_hover(monkeypatch):
    """A provider with nothing configured yields no rows rather than an error."""
    from app.endpoints.mention_types import MentionResolveRef, mention_hover

    definition = MentionDefinition(id="tenant:ticket", key="ticket", label="Ticket", provider_key="ticket_provider")

    class _Provider(MentionSearchProvider):
        key = "ticket_provider"
        label = "Tickets"
        description = ""

    async def _get_mention_type(_db, _key):
        return definition

    monkeypatch.setattr("app.endpoints.mention_types.get_mention_type", _get_mention_type)
    monkeypatch.setattr("app.endpoints.mention_types.get_provider", lambda _key: _Provider())
    monkeypatch.setattr("app.endpoints.mention_types.get_database", _fake_get_database())
    monkeypatch.setattr("app.endpoints.mention_types.set_request_tool_context", lambda *_args: None)

    response = await mention_hover(
        MentionResolveRef(type="ticket", id="TICK-1"),
        SimpleNamespace(user_id="u1", is_tenant_admin=True),
        None,
    )

    assert response.fields == []
