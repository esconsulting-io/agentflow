"""Models, providers, settings, memory and integrations workflows against the disposable stack (WF:settings/*).

Every model and embedding call is answered by ``fake_llm_provider.py``; see ``conftest.py`` for how to run.
"""

from __future__ import annotations

from collections.abc import Iterator
import json
import uuid

import httpx
import pytest

from tests.stack_e2e.platform_helpers import (
    OPENAI_MODEL,
    new_user,
    poll,
    provider_requests,
    stream_chat,
)
from tests.stack_e2e.stack_client import MAIN_AGENT_ID, echo_token

pytestmark = [pytest.mark.stack, pytest.mark.live]

# scripts/stack_e2e.sh starts the API with OPENAI_API_KEY=e2e-fake-openai.
PLATFORM_OPENAI_KEY_LAST_FOUR = "enai"


def model_list_requests(provider: httpx.Client) -> list[dict]:
    """Provider model-discovery calls (forwarded from api.openai.com / api.anthropic.com) the provider saw."""
    return [entry for entry in provider_requests(provider, "") if entry["api"] == "models"]


# --------------------------------------------------------------------------- WF:settings/list-models
def test_model_catalog_and_tenant_enablement(api: httpx.Client, provider: httpx.Client) -> None:
    """Fails if the catalog scope is wrong, a catalog model is on before it is enabled, enabling it doesn't stick,
    or the tenant scope doesn't offer exactly the enabled models the provider's own model list grants."""
    catalog = api.get("/models", params={"scope": "catalog"})
    assert catalog.status_code == 200, catalog.text
    catalog_ids = [model["id"] for model in catalog.json()]
    assert OPENAI_MODEL in catalog_ids and len(catalog_ids) == len(set(catalog_ids))
    assert all({"id", "provider", "capabilities"} <= set(model) for model in catalog.json())

    bogus = api.get("/models", params={"scope": "bogus"})
    assert bogus.status_code == 422, bogus.text

    config = api.get("/llm/config").json()
    enabled, disabled_providers = config["enabled_models"], config["disabled_providers"]
    off = [model for model in catalog_ids if model not in enabled and model.startswith("openai/")]
    assert off, "every OpenAI catalog model is already enabled; nothing proves new models default off"
    newcomer = off[0]
    try:
        saved = api.put(
            "/llm/config/availability",
            json={"disabled_providers": disabled_providers, "enabled_models": [*enabled, newcomer]},
        )
        assert saved.status_code == 200, saved.text
        assert newcomer in saved.json()["enabled_models"]
        assert newcomer in api.get("/llm/config").json()["enabled_models"]

        # Tenant scope checks each enabled model against the provider's model list (api.openai.com, forwarded to
        # the scripted provider); the first cold probe can miss the picker deadline and answer 503 Retry-After.
        tenant = poll(lambda: api.get("/models"), lambda r: r.status_code != 503, timeout=60, what="tenant /models")
        assert tenant.status_code == 200, tenant.text
        by_id = {model["id"]: model for model in tenant.json()}
        assert set(by_id) <= set(catalog_ids) and not set(off[1:]) & set(by_id), sorted(by_id)
        for model_id in (OPENAI_MODEL, newcomer):
            assert by_id[model_id]["available"] is True, by_id[model_id]
            assert by_id[model_id]["providerAccessible"] is True, by_id[model_id]
        assert any(
            entry["auth"] == "bearer" and entry["key_last_four"] == PLATFORM_OPENAI_KEY_LAST_FOUR
            for entry in model_list_requests(provider)
        ), model_list_requests(provider)
    finally:
        restored = api.put(
            "/llm/config/availability", json={"disabled_providers": disabled_providers, "enabled_models": enabled}
        )
        assert restored.status_code == 200, restored.text
    assert newcomer not in api.get("/llm/config").json()["enabled_models"]


# --------------------------------------------------------------------------- WF:settings/provider-config
def test_provider_key_and_model_settings_take_effect_without_echoing_secrets(
    api: httpx.Client, core_url: str, provider: httpx.Client
) -> None:
    """Fails if a saved provider key is echoed, validation misses a bad setting, or helper changes don't apply."""
    key = f"sk-e2e-{uuid.uuid4().hex}"
    empty = api.post("/llm/config/test-key", json={"provider": "openai", "api_key": ""})
    assert empty.json() == {"valid": False, "error": "API key cannot be empty."}
    mismatched = api.post(
        "/llm/config/test-key",
        json={"provider": "openai", "api_key": key, "models": ["anthropic/claude-haiku-4-5-20251001"]},
    )
    assert mismatched.json()["valid"] is False and "not supported for provider 'openai'" in mismatched.json()["error"]

    # Live validation lists the provider's models with the candidate key (forwarded to the scripted provider,
    # which answers by the key's marker) and never echoes the key back.
    accepted = api.post("/llm/config/test-key", json={"provider": "openai", "api_key": key, "models": [OPENAI_MODEL]})
    assert accepted.json() == {"valid": True, "error": None, "tested_models": [OPENAI_MODEL]}, accepted.text
    assert [entry["auth"] for entry in model_list_requests(provider) if entry["key_last_four"] == key[-4:]] == [
        "bearer"
    ]
    rejected_key = f"sk-e2e-rejected-{uuid.uuid4().hex}"
    rejected = api.post("/llm/config/test-key", json={"provider": "openai", "api_key": rejected_key})
    assert rejected.json()["valid"] is False and rejected.json()["error_code"] == "credential_rejected", rejected.text
    limited_key = f"sk-e2e-limited-{uuid.uuid4().hex}"
    limited = api.post(
        "/llm/config/test-key",
        json={"provider": "openai", "api_key": limited_key, "models": [OPENAI_MODEL, "openai/gpt-5.4-mini"]},
    )
    assert limited.json()["valid"] is False, limited.text
    assert (limited.json()["error_code"], limited.json()["model"]) == ("model_not_accessible", "openai/gpt-5.4-mini")
    anthropic_key = f"sk-ant-e2e-{uuid.uuid4().hex}"
    anthropic = api.post("/llm/config/test-key", json={"provider": "anthropic", "api_key": anthropic_key})
    assert anthropic.json()["valid"] is True and anthropic.json()["tested_models"], anthropic.text
    assert [e["auth"] for e in model_list_requests(provider) if e["key_last_four"] == anthropic_key[-4:]] == [
        "x-api-key"
    ]
    for candidate, response in ((rejected_key, rejected), (limited_key, limited), (anthropic_key, anthropic)):
        assert candidate not in response.text

    saved = api.post("/llm/config", json={"provider": "openai", "api_key": key})
    assert saved.status_code == 200, saved.text
    assert key not in saved.text
    assert saved.json()["has_custom_key"] is True and saved.json()["key_last_four"] == key[-4:]
    config_uuid = saved.json()["uuid"]
    config = api.get("/llm/config")
    helpers = config.json()["helper_models"]
    try:
        assert key not in config.text
        [listed] = [row for row in config.json()["configurations"] if row["uuid"] == config_uuid]
        assert listed["provider"] == "openai" and listed["key_last_four"] == key[-4:]

        validation = httpx.post(
            f"{core_url}/internal/llm/config/validate",
            json={"configs": [{"model": OPENAI_MODEL, "reasoning": {"effort": "extreme"}}, {"model": OPENAI_MODEL}]},
        )
        assert validation.status_code == 200, validation.text
        result = validation.json()
        assert result["valid"] is False
        assert [error["index"] for error in result["errors"]] == [0], result
        assert "reasoning" in result["errors"][0]["message"]

        # Point the title helper at another model; the very next chat uses it, with no cache invalidation call.
        title_helper = {**helpers, "conversation_title": "openai/gpt-5.4-nano"}
        changed = api.put("/llm/config/helper-models", json={"helper_models": title_helper})
        assert changed.status_code == 200, changed.text
        assert changed.json()["helper_models"]["conversation_title"] == "openai/gpt-5.4-nano"
        token = echo_token()
        response, events = stream_chat(api, MAIN_AGENT_ID, f"STACK_E2E_ECHO {token}")
        assert response.status_code == 200, response.text
        title_calls = poll(
            lambda: [entry for entry in provider_requests(provider, token) if entry["api"] == "chat.completions"],
            bool,
            what="title helper call",
        )
        assert [entry["model"] for entry in title_calls] == ["gpt-5.4-nano"], title_calls
        conversation_id = next(event for event in events if event["type"] == "stream_accepted")["content"]
        api.delete(f"/conversations/{conversation_id['conversation_id']}")
    finally:
        api.put("/llm/config/helper-models", json={"helper_models": helpers})
        deleted = api.delete(f"/llm/config/{config_uuid}")
        assert deleted.status_code == 200, deleted.text
    assert config_uuid not in api.get("/llm/config").text


# --------------------------------------------------------------------------- WF:settings/user-settings
def test_user_chat_settings_patch_and_reset(api: httpx.Client) -> None:
    """Fails if a user's preferences don't merge over defaults, persist, stay per-user, or reset to defaults."""
    user, other = new_user(), new_user()
    defaults = api.get("/settings/defaults")
    assert defaults.status_code == 200, defaults.text
    assert defaults.json()["user_id"] is None and defaults.json()["tenant_name"] is None
    default_settings = defaults.json()["settings"]

    current = api.get("/settings", headers=user)
    assert current.status_code == 200, current.text
    assert current.json()["settings"] == default_settings
    assert current.json()["user_id"]
    try:
        patched = api.patch(
            "/settings",
            json={
                "settings": {
                    "general": {"followUpEnabled": not default_settings["general"]["followUpEnabled"]},
                    "personalization": {"nickname": "Stacky"},
                }
            },
            headers=user,
        )
        assert patched.status_code == 200, patched.text
        reread = api.get("/settings", headers=user).json()["settings"]
        assert reread["general"]["followUpEnabled"] is not default_settings["general"]["followUpEnabled"]
        assert reread["personalization"]["nickname"] == "Stacky"
        # Untouched preferences keep their defaults.
        assert reread["general"]["streamingEnabled"] == default_settings["general"]["streamingEnabled"]
        assert reread["appearance"] == default_settings["appearance"]
        assert api.get("/settings", headers=other).json()["settings"] == default_settings

        retired = api.patch("/settings", json={"settings": {"voice": "formal"}}, headers=user)
        assert retired.status_code == 422, retired.text
    finally:
        reset = api.post("/settings/reset", headers=user)
    assert reset.status_code == 200, reset.text
    assert reset.json()["settings"] == default_settings
    assert api.get("/settings", headers=user).json()["settings"] == default_settings


# --------------------------------------------------------------------------- WF:settings/memory
def test_memories_are_created_edited_recalled_and_deleted(api: httpx.Client, provider: httpx.Client) -> None:
    """Fails if memory CRUD, timezone-aware expiry, filtered listing or embedding-backed recall into chat break."""
    user = new_user()
    naive = api.post(
        "/memories",
        json={"kind": "archival", "content": "naive timestamp", "valid_until": "2030-01-01T00:00:00"},
        headers=user,
    )
    assert naive.status_code == 422, naive.text

    canary = uuid.uuid4().hex[:8]
    archival = api.post(
        "/memories",
        json={
            "kind": "archival",
            "content": f"The {canary} deploy window is Thursday evening",
            "valid_until": "2030-01-01T09:00:00+02:00",
        },
        headers=user,
    )
    assert archival.status_code == 201, archival.text
    archival_id = archival.json()["id"]
    # Timestamps are ISO 8601 UTC ending in Z.
    assert archival.json()["valid_until"] == "2030-01-01T07:00:00Z"
    assert provider_requests(provider, canary), "archival memory was stored without an embedding call"
    core = api.post("/memories", json={"kind": "core", "content": "Prefers concise answers"}, headers=user)
    assert core.status_code == 201, core.text
    core_id = core.json()["id"]
    try:
        listed = api.get("/memories", headers=user).json()
        assert {row["id"] for row in listed["memories"]} == {archival_id, core_id} and listed["total"] == 2
        only_archival = api.get("/memories", params={"kind": "archival"}, headers=user).json()["memories"]
        assert [row["id"] for row in only_archival] == [archival_id]

        # Edits are optimistic: they name the version they replace.
        current = api.get(f"/memories/{archival_id}", headers=user).json()
        stale = api.patch(
            f"/memories/{archival_id}",
            json={"content": "stale edit", "valid_until": None, "expected_updated_at": "2000-01-01T00:00:00Z"},
            headers=user,
        )
        assert stale.status_code == 409, stale.text
        edited = api.patch(
            f"/memories/{archival_id}",
            json={
                "content": f"The {canary} deploy window is Friday morning",
                "valid_until": None,
                "expected_updated_at": current["updated_at"],
            },
            headers=user,
        )
        assert edited.status_code == 200, edited.text
        assert edited.json()["valid_until"] is None and "Friday" in edited.json()["content"]

        # POST /memories/recall was removed (#2440); recall now reaches the user through chat. With archival
        # auto-recall on, the turn embeds the message and recalls only this user's matching memory into the turn.
        def recall_turn(headers: dict[str, str]) -> list[dict]:
            token = echo_token()
            response, events = stream_chat(
                api,
                MAIN_AGENT_ID,
                f"STACK_E2E_ECHO {token} when is the {canary} deploy window",
                headers=headers,
                memory_policy={"archival_auto_recall": True},
            )
            assert response.status_code == 200, response.text
            [accepted] = [event for event in events if event["type"] == "stream_accepted"]
            assert any(f"STACK_E2E_REPLY {token}" in json.dumps(event) for event in events), events[-3:]
            conversation_id = accepted["content"]["conversation_id"]
            try:
                timeline = api.get(f"/conversations/{conversation_id}/timeline", headers=headers)
                assert timeline.status_code == 200, timeline.text
                # The timeline shows the owner what was recalled as a memory_recall event of the turn.
                recalls = [
                    event["content"]
                    for event in _dicts(timeline.json())
                    if (event.get("metadata") or {}).get("content_type") == "memory_recall"
                ]
                return [memory for recall in recalls for memory in recall["memories"]]
            finally:
                api.delete(f"/conversations/{conversation_id}", headers=headers)

        recalled = recall_turn(user)
        assert [memory["id"] for memory in recalled] == [archival_id], recalled
        assert recalled[0]["content"].endswith("Friday morning")
        assert recall_turn(new_user()) == [], "another user's memory must not be recalled"
    finally:
        for memory_id in (archival_id, core_id):
            api.delete(f"/memories/{memory_id}", headers=user)
    assert api.get(f"/memories/{archival_id}", headers=user).status_code == 404
    assert api.get("/memories", headers=user).json()["total"] == 0


def _dicts(value: object) -> Iterator[dict]:
    """Every JSON object nested anywhere in ``value``."""
    if isinstance(value, dict):
        yield value
        value = list(value.values())
    if isinstance(value, list):
        for item in value:
            yield from _dicts(item)


# --------------------------------------------------------------------------- WF:settings/integrations
def test_integrations_save_credentials_and_install_custom_api_tools(api: httpx.Client) -> None:
    """Fails if integration secrets are echoed, a custom API doesn't install its tools, or its probe isn't reported."""
    listed = api.get("/integrations")
    assert listed.status_code == 200, listed.text
    native = {row["id"]: row for row in listed.json()["integrations"]}
    assert native["newsapi"]["status"] == "unconfigured"

    secret = f"e2e-secret-{uuid.uuid4().hex}"
    saved = api.put("/integrations/newsapi", json={"credentials": {"api_key": secret}})
    try:
        assert saved.status_code == 200, saved.text
        assert secret not in saved.text
        assert saved.json()["configured"] is True
        assert saved.json()["field_status"] == [
            {"id": "api_key", "configured": True, "last_four": secret[-4:], "source": "tenant"}
        ]
        assert secret not in api.get("/integrations").text
        unknown_field = api.put("/integrations/newsapi", json={"credentials": {"token": secret}})
        assert unknown_field.status_code == 400 and secret not in unknown_field.text
    finally:
        api.delete("/integrations/newsapi")
    assert api.get("/integrations/newsapi").json()["status"] == "unconfigured"

    slug = f"stack_e2e_{uuid.uuid4().hex[:6]}"
    api_key = f"e2e-custom-{uuid.uuid4().hex}"
    definition = {
        "slug": slug,
        "display_name": "Stack E2E API",
        "description": "Disposable custom API",
        # RFC 6761 ``.invalid`` never resolves, so the connection probe below stays on the runner.
        "base_url": "https://stack-e2e.invalid",
        "auth_type": "bearer",
        "test_method": "GET",
        "test_path": "/ping",
        "api_key": api_key,
        "operations": [{"key": "get_status", "description": "Read the status", "method": "GET", "path": "/status"}],
        "agent_ids": [MAIN_AGENT_ID],
    }
    assert api.post("/integrations", json={**definition, "base_url": "http://stack-e2e.invalid"}).status_code == 400
    created = api.post("/integrations", json=definition)
    assert created.status_code == 201, created.text
    integration = created.json()
    integration_id = integration["id"]
    tool_name = f"api_{slug}_get_status"
    try:
        assert api_key not in created.text
        assert integration["kind"] == "custom_api" and integration["configured"] is True
        assert integration["field_status"][0]["last_four"] == api_key[-4:]
        assert [binding["tool_name"] for binding in integration["tool_bindings"]] == [tool_name]
        agent_tools = api.get(f"/agents/{MAIN_AGENT_ID}/tools").json()
        assert tool_name in [tool["name"] for tool in agent_tools]

        probe = api.post(f"/integrations/{integration_id}/test")
        assert probe.status_code == 200, probe.text
        assert probe.json() == {"ok": False, "error": "Connection test failed. Check the API URL and authentication."}
        stored = api.get(f"/integrations/{integration_id}").json()
        assert stored["status"] == "error" and stored["last_test_error"] == probe.json()["error"]
        assert stored["last_tested_at"]
        assert api_key not in api.get(f"/integrations/{integration_id}").text
    finally:
        deleted = api.delete(f"/integrations/{integration_id}")
        assert deleted.status_code == 200, deleted.text
    assert tool_name not in [tool["name"] for tool in api.get(f"/agents/{MAIN_AGENT_ID}/tools").json()]
    assert api.get(f"/integrations/{integration_id}").status_code == 404
