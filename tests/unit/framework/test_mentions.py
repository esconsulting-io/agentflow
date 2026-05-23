from __future__ import annotations

from fastapi import HTTPException
import pytest

from app.endpoints.mention_types import MentionTypeCreateRequest, _validate_definition_payload
from framework.context.resolvers.dynamic_mentions import resolve_dynamic_mention_entities
from framework.mentions.catalog import get_mention_type
from framework.mentions.defaults import BUILTIN_MENTION_DEFINITIONS
from framework.mentions.models import MentionDefinition
from framework.mentions.providers import MentionProviderError, hydrate_mention_context, search_mentions

SPA_SUPPORTED_MENTION_ICONS = {
    "keyword-tag",
    "database",
    "description",
    "building_office",
    "paid",
    "person",
    "calendar_month",
    "email",
    "mark_email_unread",
    "lock",
    "chat",
    "group",
    "task",
    "label-3",
}


class _MentionDb:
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
            "drawer_config": {"type": "record"},
            "enrichment_config": {},
            "is_enabled": True,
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
            "drawer_config": {"type": "record"},
            "enrichment_config": {"template": "Ticket {id}: {name} ({status})"},
            "is_enabled": True,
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
    hydrated = await hydrate_mention_context(definition, ref_id="TICK-1", ref_name="Fallback")

    assert options[0]["id"] == "TICK-1"
    assert options[0]["subtitle"] == "Priority <high>"
    assert hydrated is not None
    assert hydrated["system"] == "dynamic"
    assert hydrated["type"] == "support_ticket"
    assert hydrated["content"] == "Ticket TICK-1: Login is broken is Escalated &lt;script&gt;"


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
async def test_placeholder_provider_fails_loudly_in_generic_search():
    definition = MentionDefinition(
        id="2c8e7281-cb41-4f0a-9352-643884281a4d",
        key="account",
        label="Account",
        provider_key="crm",
    )

    with pytest.raises(MentionProviderError, match="existing picker"):
        await search_mentions(definition, query="acme", limit=5)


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


def test_mention_type_create_default_icon_is_spa_supported():
    request = MentionTypeCreateRequest(
        key="support_ticket",
        label="Support ticket",
    )

    assert request.icon == "keyword-tag"
    assert request.icon in SPA_SUPPORTED_MENTION_ICONS


def test_builtin_mention_icons_are_spa_supported():
    unsupported_icons = sorted(
        {definition.icon for definition in BUILTIN_MENTION_DEFINITIONS} - SPA_SUPPORTED_MENTION_ICONS
    )

    assert unsupported_icons == []


def test_mention_type_validation_rejects_placeholder_provider_for_custom_types():
    request = MentionTypeCreateRequest(
        key="support_ticket",
        label="Support ticket",
        provider_key="crm",
    )

    with pytest.raises(HTTPException) as exc_info:
        _validate_definition_payload(request)

    assert exc_info.value.status_code == 400
    assert "not available for tenant-configured mention types" in str(exc_info.value.detail)
