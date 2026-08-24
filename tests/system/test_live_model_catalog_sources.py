"""Opt-in end-to-end contract for provider model catalogs.

The tests perform catalog reads only and never send inference requests. The
primary contract uses public sources; the credential-backed shard verifies
first-party inventories when provider keys are configured. The shard
publishes the authenticated API payload as a cross-repository SPA contract
artifact after proving refresh, durable persistence, restart loading, registry
activation, and endpoint parity.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

from fastapi import FastAPI
import httpx
from httpx import ASGITransport, AsyncClient
import pytest
import sqlalchemy as sa

from app.endpoints import llm, meta
from config import settings as config_settings
from framework.billing.provider_receipts import requires_exact_provider_cost_receipt
from framework.database.tenant_provisioning import TenantProvisioner
from framework.llm import model_catalog, model_catalog_store
from framework.llm.helper_models import AgentFlowLLMHelper
from framework.llm.model_catalog import ModelCatalogService
from framework.llm.model_registry import (
    get_active_catalog_snapshot_id,
    get_agentflow_model_catalog_ids,
    get_canonical_model_id,
    get_model_access_catalog_ids,
    get_model_category,
    get_model_provider,
    get_model_spec,
    is_catalog_model,
    is_model_currently_available,
    serialize_rate_table,
    supports_tools,
)
from framework.llm.provider_catalog_sources import (
    ProviderCatalogSourceSuccess,
)
from framework.services.tenant_llm_service import (
    SUPPORTED_EMBEDDING_MODEL_IDS,
    ResolvedModelPricing,
    TenantModelPolicy,
    get_supported_byo_model_ids,
)
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [
    pytest.mark.system,
    pytest.mark.real_api,
    pytest.mark.llm_integration,
    pytest.mark.database,
]

_EXPECTED_LAGUNA_IDS = {
    "openrouter/poolside/laguna-s-2.1",
    "openrouter/poolside/laguna-s-2.1:free",
    "openrouter/poolside/laguna-xs-2.1",
    "openrouter/poolside/laguna-xs-2.1:free",
}
_OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
_TEST_INSTALLATION_ID = "00000000-0000-4000-8000-000000000042"
_DIRECT_PROVIDER_CREDENTIAL_ENV_VARS = (
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "OPENAI_API_KEY",
    "OPENROUTER_API_KEY",
    "XAI_API_KEY",
)
_REQUIRE_DIRECT_PROVIDER_KEYS_ENV = "MODEL_CATALOG_REQUIRE_DIRECT_PROVIDER_KEYS"


@dataclass(frozen=True)
class _OpenRouterSourceOracle:
    """Expected OpenRouter partitions derived only from its public response."""

    source_model_ids: frozenset[str]
    model_access_ids: frozenset[str]
    agentflow_ids: frozenset[str]
    byo_ids: frozenset[str]


@dataclass(frozen=True)
class _ProducerSourceIdentity:
    head_sha: str
    source_sha256: str
    dirty: bool


def _producer_source_identity(root: Path) -> _ProducerSourceIdentity:
    """Identify the exact tracked and non-ignored source tree that produced the contract."""
    head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    status = subprocess.check_output(
        ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all"],
        cwd=root,
    )
    listed = subprocess.check_output(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=root,
    )
    digest = sha256()
    for raw_relative_path in sorted(path for path in listed.split(b"\0") if path):
        relative_path = os.fsdecode(raw_relative_path)
        source_path = root / relative_path
        digest.update(len(raw_relative_path).to_bytes(8, "big"))
        digest.update(raw_relative_path)
        if source_path.is_symlink():
            content = os.fsencode(os.readlink(source_path))
            kind = b"symlink"
        elif source_path.is_file():
            content = source_path.read_bytes()
            kind = b"file"
        else:
            content = b""
            kind = b"missing"
        digest.update(len(kind).to_bytes(8, "big"))
        digest.update(kind)
        digest.update(len(content).to_bytes(8, "big"))
        digest.update(content)
    return _ProducerSourceIdentity(head_sha=head_sha, source_sha256=digest.hexdigest(), dirty=bool(status))


def _is_exact_provider_qualified_id(model_id: object) -> bool:
    if not isinstance(model_id, str) or not model_id or model_id != model_id.strip():
        return False
    if any(char.isspace() for char in model_id):
        return False
    provider, separator, route_id = model_id.partition("/")
    return bool(
        separator == "/"
        and provider
        and route_id
        and provider[0].isalpha()
        and all(char.islower() or char.isdigit() or char in {"_", "-"} for char in provider)
    )


def _is_chat_route(model_id: str) -> bool:
    route_id = model_id.split("/", 1)[-1].lower()
    return "embedding" not in route_id and "rerank" not in route_id


def _openrouter_source_oracle(raw_models: object) -> _OpenRouterSourceOracle:
    """Build the endpoint oracle without using AgentFlow catalog helpers."""
    if not isinstance(raw_models, list):
        raise AssertionError("OpenRouter's public response must contain a data list")

    source_model_ids: set[str] = set()
    tool_capable_ids: set[str] = set()
    for raw_model in raw_models:
        if not isinstance(raw_model, dict):
            continue
        route_id = raw_model.get("id")
        if not isinstance(route_id, str) or not route_id:
            continue
        canonical_id = f"openrouter/{route_id}"
        if not _is_exact_provider_qualified_id(canonical_id):
            continue
        source_model_ids.add(canonical_id)
        supported_parameters = raw_model.get("supported_parameters")
        if isinstance(supported_parameters, list) and "tools" in supported_parameters:
            tool_capable_ids.add(canonical_id)

    model_access_ids = {model_id for model_id in source_model_ids if _is_chat_route(model_id)}
    agentflow_ids = model_access_ids & tool_capable_ids
    byo_ids = {
        model_id for model_id in source_model_ids if not _is_chat_route(model_id) or model_id in tool_capable_ids
    }
    return _OpenRouterSourceOracle(
        source_model_ids=frozenset(source_model_ids),
        model_access_ids=frozenset(model_access_ids),
        agentflow_ids=frozenset(agentflow_ids),
        byo_ids=frozenset(byo_ids),
    )


def _provider_partition(model_ids: object, provider: str) -> frozenset[str]:
    if not isinstance(model_ids, (list, tuple, set, frozenset)):
        raise AssertionError(f"Expected a model-id collection, got {type(model_ids).__name__}")
    return frozenset(
        model_id for model_id in model_ids if isinstance(model_id, str) and model_id.startswith(f"{provider}/")
    )


def _model_payload_partition(models: object, provider: str) -> frozenset[str]:
    if not isinstance(models, list):
        raise AssertionError(f"Expected a model payload list, got {type(models).__name__}")
    return frozenset(
        model["id"]
        for model in models
        if isinstance(model, dict) and isinstance(model.get("id"), str) and model["id"].startswith(f"{provider}/")
    )


def _assert_exact_partition(*, surface: str, actual: frozenset[str], expected: frozenset[str]) -> None:
    missing = sorted(expected - actual)
    unexpected = sorted(actual - expected)
    assert not missing and not unexpected, (
        f"{surface} does not exactly match its authoritative provider source; "
        f"missing={missing[:20]!r}, unexpected={unexpected[:20]!r}"
    )


@pytest.fixture(scope="module", autouse=True)
def _require_database_url() -> None:
    if not os.getenv("DATABASE_URL"):
        pytest.fail("The live model catalog contract requires DATABASE_URL for a disposable PostgreSQL database")


def _database_url(database_name: str) -> str:
    return (
        sa.engine.make_url(os.environ["DATABASE_URL"])
        .set(drivername="postgresql+psycopg", database=database_name)
        .render_as_string(hide_password=False)
    )


@asynccontextmanager
async def _disposable_catalog_database() -> AsyncIterator[str]:
    database_name = f"model-catalog-live-{uuid4().hex[:10]}"
    provisioner = TenantProvisioner()
    if not await provisioner.create_database(database_name):
        raise RuntimeError(f"Disposable model catalog database already exists: {database_name}")
    try:
        database_url = _database_url(database_name)
        engine = sa.create_engine(database_url, poolclass=sa.pool.NullPool)
        try:
            with engine.connect() as connection:
                actual = connection.scalar(sa.text("SELECT current_database()"))
        finally:
            engine.dispose()
        if actual != database_name:
            raise RuntimeError(f"Refusing test write: expected {database_name!r}, connected to {actual!r}")
        yield database_url
    finally:
        await model_catalog_store.close_model_catalog_store()
        result = await provisioner.deprovision_tenant(
            database_name,
            force=True,
            deprovision_s3_bucket=False,
        )
        if not result.database_dropped:
            raise RuntimeError(f"Disposable model catalog database was not dropped: {database_name}")


async def _migrate_catalog_database(database_url: str) -> None:
    root = Path(__file__).parents[2]
    env = os.environ.copy()
    env["AGENTFLOW_CONTROL_DATABASE_URL"] = database_url
    env["AGENTFLOW_INSTALLATION_ID"] = _TEST_INSTALLATION_ID
    env["PYTHON_DOTENV_DISABLED"] = "1"
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        str(root / "scripts" / "migrate_model_catalog.py"),
        cwd=root,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    assert process.returncode == 0, (stdout + stderr).decode(errors="replace")


def _registry_rates(model_ids: list[str]) -> dict[str, dict[str, str] | None]:
    rates: dict[str, dict[str, str] | None] = {}
    for model_id in model_ids:
        spec = get_model_spec(model_id)
        rates[model_id] = (
            serialize_rate_table(spec.cost_per_1k_tokens)
            if spec is not None and spec.cost_per_1k_tokens is not None
            else None
        )
    return rates


def _api_rates(models: list[dict[str, object]], key: str) -> dict[str, dict[str, str] | None]:
    return {str(model["id"]): model.get(key) for model in models}  # type: ignore[return-value]


_CONTRACT_MODEL_METADATA_FIELDS = (
    "available",
    "availability_reason",
    "catalog_source",
    "pricing_mode",
    "rate_card_id",
    "rate_card_source",
    "rate_card_source_version",
    "rate_card_effective_from",
    "rate_card_entries",
    "provider_accessible",
    "provider_access_reason",
)


def _contract_models(
    model_ids: list[str],
    rates: dict[str, dict[str, str] | None],
    options_by_id: dict[str, dict[str, object]],
) -> list[dict[str, object]]:
    result: list[dict[str, object]] = []
    for model_id in model_ids:
        model_rates = rates[model_id]
        option = options_by_id[model_id]
        result.append(
            {
                "id": model_id,
                "cost_per_1k_tokens": (dict(sorted(model_rates.items())) if model_rates is not None else None),
                **{field: option[field] for field in _CONTRACT_MODEL_METADATA_FIELDS},
            }
        )
    return result


def _write_spa_contract(
    *,
    snapshot_id: str,
    configuration: dict[str, object],
    model_options: dict[str, object],
    available_models: list[dict[str, object]],
    model_ids: list[str],
    rates: dict[str, dict[str, str] | None],
    openrouter_oracle: _OpenRouterSourceOracle,
    direct_provider_source_ids: dict[str, frozenset[str]],
) -> dict[str, object]:
    producer = _producer_source_identity(Path(__file__).resolve().parents[2])
    if os.getenv("MODEL_AVAILABILITY_CONTRACT_REQUIRE_CLEAN", "").strip().lower() in {"1", "true", "yes", "on"}:
        assert not producer.dirty, "Merge-readiness contracts must be generated from a clean AgentFlow source tree"
    catalog_options = model_options["agentflow_catalog_models"]
    assert isinstance(catalog_options, list)
    catalog_options_by_id = {str(option["id"]): option for option in catalog_options}
    models = _contract_models(model_ids, rates, catalog_options_by_id)
    source_hash = sha256(json.dumps(models, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    byo_options = model_options["byo_credential_models"]
    assert isinstance(byo_options, list)
    byo_models = [
        {
            "id": option["id"],
            "cost_per_1k_tokens": option.get("cost_per_1k_tokens_exact"),
            **{field: option[field] for field in _CONTRACT_MODEL_METADATA_FIELDS},
        }
        for option in byo_options
    ]
    byo_source_hash = sha256(json.dumps(byo_models, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    openrouter_source_model_ids = sorted(openrouter_oracle.source_model_ids)
    openrouter_source_hash = sha256(json.dumps(openrouter_source_model_ids, separators=(",", ":")).encode()).hexdigest()
    direct_provider_sources = {
        provider: {
            "source_hash": sha256(json.dumps(sorted(source_model_ids), separators=(",", ":")).encode()).hexdigest(),
            "model_ids": sorted(source_model_ids),
        }
        for provider, source_model_ids in sorted(direct_provider_source_ids.items())
    }
    payload = {
        "schema_version": 3,
        "generated_by": "tests/system/test_live_model_catalog_sources.py",
        "producer_head_sha": producer.head_sha,
        "producer_source_sha256": producer.source_sha256,
        "producer_dirty": producer.dirty,
        "snapshot_id": snapshot_id,
        "source_hash": source_hash,
        "models": models,
        "byo_source_hash": byo_source_hash,
        "byo_models": byo_models,
        "openrouter_source": {
            "source_hash": openrouter_source_hash,
            "model_ids": openrouter_source_model_ids,
            "model_access_ids": sorted(openrouter_oracle.model_access_ids),
            "agentflow_ids": sorted(openrouter_oracle.agentflow_ids),
            "byo_ids": sorted(openrouter_oracle.byo_ids),
        },
        "direct_provider_sources": direct_provider_sources,
        "configuration": configuration,
        "model_options": model_options,
        "available_models": available_models,
    }
    output = os.getenv("MODEL_AVAILABILITY_CONTRACT_OUTPUT")
    if output:
        destination = Path(output)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return payload


async def _empty_model_ids(_tenant_id: str) -> frozenset[str]:
    return frozenset()


async def _all_model_ids_priceable(
    _tenant_id: str,
    model_ids: list[str],
    *,
    credential_mode: str,
) -> dict[str, bool]:
    del credential_mode
    return dict.fromkeys(model_ids, True)


async def _all_model_ids_have_pricing_details(
    _tenant_id: str,
    model_ids: list[str],
    *,
    credential_mode: str,
) -> dict[str, ResolvedModelPricing]:
    del credential_mode
    snapshot_id = get_active_catalog_snapshot_id()
    result: dict[str, ResolvedModelPricing] = {}
    for model_id in model_ids:
        spec = get_model_spec(model_id)
        if requires_exact_provider_cost_receipt(model_id) or (spec is not None and spec.cost_per_1k_tokens is not None):
            result[model_id] = ResolvedModelPricing(priceable=True)
            continue
        if snapshot_id is not None and model_catalog.has_catalog_rate_card_pricing(model_id):
            provider = get_model_provider(model_id, default=None)
            result[model_id] = ResolvedModelPricing(
                priceable=True,
                rate_card_id=(f"provider-rate-card:{snapshot_id}:{provider}" if provider is not None else None),
            )
            continue
        result[model_id] = ResolvedModelPricing(priceable=False)
    return result


async def _authenticated_model_api_payloads(
    monkeypatch: pytest.MonkeyPatch,
    *,
    enabled_model_ids: list[str],
) -> tuple[dict[str, object], dict[str, object], list[dict[str, object]]]:
    api = FastAPI()
    api.include_router(llm.router)
    api.include_router(meta.router, prefix="/api/v1")
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id("system|provider-catalog-contract"),
        tenant_name="provider-catalog-contract",
        token_scopes=("agentflow:admin",),
    )
    api.dependency_overrides[llm.get_current_principal] = lambda: principal
    api.dependency_overrides[meta.get_current_user] = lambda: principal
    tenant_policy = TenantModelPolicy(
        mode="platform",
        configured_providers=frozenset(),
        allowed_models=frozenset(),
        enabled_models=frozenset(enabled_model_ids),
    )

    helper_models = {helper.value: None for helper in AgentFlowLLMHelper}

    async def get_model_policy_with_helpers(_tenant_id: str):
        return tenant_policy, helper_models

    async def get_model_configuration_snapshot(_tenant_id: str):
        return [], tenant_policy, helper_models

    tenant_service = SimpleNamespace(
        get_tenant_bedrock_discovered_model_ids=_empty_model_ids,
        get_model_configuration_snapshot=get_model_configuration_snapshot,
        get_model_policy_with_helpers=get_model_policy_with_helpers,
        resolve_model_pricing_availability=_all_model_ids_priceable,
        resolve_model_pricing_details=_all_model_ids_have_pricing_details,
    )
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: tenant_service)
    monkeypatch.setattr(meta, "get_tenant_llm_service", lambda: tenant_service)

    async with AsyncClient(transport=ASGITransport(app=api), base_url="http://test") as client:
        configuration_response = await client.get("/llm/config")
        model_options_response = await client.get("/llm/config/model-options")
        available_models_response = await client.get("/api/v1/models")
    assert configuration_response.status_code == 200, configuration_response.text
    assert model_options_response.status_code == 200, model_options_response.text
    assert available_models_response.status_code == 200, available_models_response.text
    return configuration_response.json(), model_options_response.json(), available_models_response.json()


@pytest.mark.parametrize("credential_mode", ["public", "first_party"], ids=["public", "first-party"])
@pytest.mark.asyncio
async def test_live_catalog_refresh_persists_restarts_and_keeps_both_model_apis_exact(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    credential_mode: str,
) -> None:
    required_keys = {
        "openai": os.getenv("OPENAI_API_KEY", "").strip(),
        "anthropic": os.getenv("ANTHROPIC_API_KEY", "").strip(),
        "google": os.getenv("GEMINI_API_KEY", "").strip(),
        "xai": os.getenv("XAI_API_KEY", "").strip(),
    }
    if credential_mode == "first_party":
        require_all_direct_provider_keys = os.getenv(_REQUIRE_DIRECT_PROVIDER_KEYS_ENV, "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        missing_providers = sorted(provider for provider, api_key in required_keys.items() if not api_key)
        if require_all_direct_provider_keys and missing_providers:
            pytest.fail(
                f"{_REQUIRE_DIRECT_PROVIDER_KEYS_ENV}=true requires first-party credentials for: "
                f"{', '.join(missing_providers)}"
            )
        if not any(required_keys.values()):
            pytest.skip("Credential-backed provider inventories are not configured")
    else:
        for credential_env_var in _DIRECT_PROVIDER_CREDENTIAL_ENV_VARS:
            monkeypatch.delenv(credential_env_var, raising=False)
        required_keys = dict.fromkeys(required_keys, "")

    raw_openrouter_models: list[dict[str, Any]] | None = None
    direct_inventory_results: dict[str, object] = {}
    direct_inventory_refresh_calls = 0
    xai_inventory_models: list[dict[str, Any]] | None = None
    xai_inventory_refresh_calls = 0
    original_get = httpx.AsyncClient.get
    original_direct_inventory_refresh = model_catalog._fetch_direct_provider_inventories
    original_xai_inventory_refresh = model_catalog._fetch_xai_models

    async def capture_openrouter_response(
        client: httpx.AsyncClient,
        url: str,
        *args: Any,
        **kwargs: Any,
    ) -> httpx.Response:
        nonlocal raw_openrouter_models
        response = await original_get(client, url, *args, **kwargs)
        if str(url) == _OPENROUTER_MODELS_URL:
            headers = kwargs.get("headers")
            assert not isinstance(headers, dict) or "Authorization" not in headers
            payload = json.loads(response.content, parse_float=Decimal)
            raw_models = payload.get("data") if isinstance(payload, dict) else None
            if isinstance(raw_models, list):
                raw_openrouter_models = [model for model in raw_models if isinstance(model, dict)]
        return response

    monkeypatch.setattr(httpx.AsyncClient, "get", capture_openrouter_response)

    def capture_direct_provider_inventories(
        *,
        openai_api_key: str | None,
        anthropic_api_key: str | None,
        gemini_api_key: str | None,
    ):
        nonlocal direct_inventory_refresh_calls
        direct_inventory_refresh_calls += 1
        received_keys = {
            "openai": openai_api_key,
            "anthropic": anthropic_api_key,
            "google": gemini_api_key,
        }
        if credential_mode == "first_party" and received_keys != {
            provider: required_keys[provider] for provider in ("openai", "anthropic", "google")
        }:
            raise AssertionError("ModelCatalogService.refresh did not retain direct-provider credentials")
        results = original_direct_inventory_refresh(
            openai_api_key=openai_api_key,
            anthropic_api_key=anthropic_api_key,
            gemini_api_key=gemini_api_key,
        )
        direct_inventory_results.update(results)
        return results

    async def capture_xai_inventory(
        client: httpx.AsyncClient,
        *,
        api_key: str | None,
    ) -> list[dict[str, Any]] | None:
        nonlocal xai_inventory_models, xai_inventory_refresh_calls
        xai_inventory_refresh_calls += 1
        if credential_mode == "first_party" and api_key != required_keys["xai"]:
            raise AssertionError("ModelCatalogService.refresh did not retain the xAI credential")
        result = await original_xai_inventory_refresh(client, api_key=api_key)
        xai_inventory_models = result
        return result

    def forbid_sync_inference(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("Live model-catalog verification must never send a billable inference request")

    async def forbid_async_inference(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("Live model-catalog verification must never send a billable inference request")

    monkeypatch.setattr(model_catalog, "_fetch_direct_provider_inventories", capture_direct_provider_inventories)
    monkeypatch.setattr(model_catalog, "_fetch_xai_models", capture_xai_inventory)
    monkeypatch.setattr(httpx.Client, "post", forbid_sync_inference)
    monkeypatch.setattr(httpx.AsyncClient, "post", forbid_async_inference)

    async with _disposable_catalog_database() as database_url:
        await _migrate_catalog_database(database_url)
        monkeypatch.setattr(config_settings, "MODEL_CATALOG_AUTO_REFRESH", True)
        monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", database_url)
        monkeypatch.setattr(config_settings, "AGENTFLOW_INSTALLATION_ID", _TEST_INSTALLATION_ID)
        monkeypatch.setattr(config_settings, "MODEL_CATALOG_SNAPSHOT_PATH", str(tmp_path / "catalog.json"))
        await model_catalog_store.close_model_catalog_store()

        refreshed_service = ModelCatalogService()
        restarted_service = ModelCatalogService()
        try:
            snapshot = await refreshed_service.refresh()
            assert direct_inventory_refresh_calls == 1
            assert xai_inventory_refresh_calls == 1
            assert raw_openrouter_models is not None, "OpenRouter's public catalog response was not captured"
            openrouter_oracle = _openrouter_source_oracle(raw_openrouter_models)
            assert len(openrouter_oracle.source_model_ids) >= 100
            assert openrouter_oracle.source_model_ids & _EXPECTED_LAGUNA_IDS == _EXPECTED_LAGUNA_IDS

            direct_provider_source_ids: dict[str, frozenset[str]] = {}
            if credential_mode == "first_party":
                expected_http_providers = {
                    provider for provider in ("openai", "anthropic", "google") if required_keys[provider]
                }
                assert set(direct_inventory_results) == expected_http_providers
                for provider, result in direct_inventory_results.items():
                    assert isinstance(result, ProviderCatalogSourceSuccess), (
                        f"{provider} first-party model inventory failed: "
                        f"{getattr(result, 'error_type', 'unknown')}: {getattr(result, 'error', 'unknown')}"
                    )
                    assert result.models, f"{provider} first-party model inventory was empty"
                    canonical_provider = "gemini" if provider == "google" else provider
                    canonicalized_source_ids = [
                        get_canonical_model_id(model.canonical_id) or model.canonical_id for model in result.models
                    ]
                    source_ids = frozenset(canonicalized_source_ids)
                    assert len(source_ids) == len(result.models)
                    assert all(model_id.startswith(f"{canonical_provider}/") for model_id in source_ids)
                    direct_provider_source_ids[canonical_provider] = source_ids
                if required_keys["xai"]:
                    assert xai_inventory_models, "xAI first-party model inventory was empty or unavailable"
                    xai_source_ids = frozenset(
                        f"xai/{model['id']}"
                        for model in xai_inventory_models
                        if isinstance(model.get("id"), str) and model["id"]
                    )
                    assert len(xai_source_ids) == len(xai_inventory_models)
                    direct_provider_source_ids["xai"] = xai_source_ids
                else:
                    assert xai_inventory_models is None
                for provider, source_ids in direct_provider_source_ids.items():
                    _assert_exact_partition(
                        surface=f"refreshed {provider} first-party snapshot partition",
                        actual=_provider_partition(snapshot.available_model_ids, provider),
                        expected=source_ids,
                    )
                    source_version_key = (
                        "xai"
                        if provider == "xai"
                        else "google_inventory"
                        if provider == "gemini"
                        else f"{provider}_inventory"
                    )
                    assert snapshot.source_versions[source_version_key] != "unavailable"
            else:
                assert direct_inventory_results == {}
                assert xai_inventory_models is None

            refreshed_visible_ids = get_model_access_catalog_ids()
            refreshed_invocable_ids = get_agentflow_model_catalog_ids()
            refreshed_rates = _registry_rates(refreshed_visible_ids)
            _assert_exact_partition(
                surface="refreshed snapshot",
                actual=_provider_partition(snapshot.available_model_ids, "openrouter"),
                expected=openrouter_oracle.source_model_ids,
            )
            _assert_exact_partition(
                surface="refreshed Model Access registry",
                actual=_provider_partition(refreshed_visible_ids, "openrouter"),
                expected=openrouter_oracle.model_access_ids,
            )
            _assert_exact_partition(
                surface="refreshed AgentFlow registry",
                actual=_provider_partition(refreshed_invocable_ids, "openrouter"),
                expected=openrouter_oracle.agentflow_ids,
            )

            await model_catalog_store.close_model_catalog_store()
            refreshed_service.clear()
            assert get_model_access_catalog_ids() == []
            assert get_agentflow_model_catalog_ids() == []

            assert await restarted_service.load_persisted_snapshot_from_database() is True
            assert restarted_service.active_snapshot_id == snapshot.snapshot_id
            restarted_visible_ids = get_model_access_catalog_ids()
            restarted_invocable_ids = get_agentflow_model_catalog_ids()
            restarted_rates = _registry_rates(restarted_visible_ids)
            assert restarted_visible_ids == refreshed_visible_ids
            assert restarted_invocable_ids == refreshed_invocable_ids
            assert restarted_rates == refreshed_rates
            assert restarted_service._active is not None
            _assert_exact_partition(
                surface="database-restarted snapshot",
                actual=_provider_partition(restarted_service._active.available_model_ids, "openrouter"),
                expected=openrouter_oracle.source_model_ids,
            )
            for provider, source_ids in direct_provider_source_ids.items():
                _assert_exact_partition(
                    surface=f"database-restarted {provider} first-party snapshot partition",
                    actual=_provider_partition(restarted_service._active.available_model_ids, provider),
                    expected=source_ids,
                )

            configuration, model_options, available_models = await _authenticated_model_api_payloads(
                monkeypatch,
                enabled_model_ids=restarted_invocable_ids,
            )
            assert any(option["provider"] == "openrouter" for option in configuration["provider_options"])
            option_models = model_options["agentflow_catalog_models"]
            byo_models = model_options["byo_credential_models"]
            assert isinstance(option_models, list)
            assert isinstance(byo_models, list)
            assert [model["id"] for model in option_models] == restarted_visible_ids
            scoped_invocable_ids = [model["id"] for model in option_models if model["available"]]
            # Tenant policy retains selected models even when the current
            # credential billing scope cannot invoke them. The separately
            # projected available_chat_models list is the executable subset.
            assert configuration["enabled_models"] == restarted_invocable_ids
            assert configuration["available_chat_models"] == scoped_invocable_ids
            expected_byo_ids = [
                model_id
                for model_id in get_supported_byo_model_ids()
                if (
                    model_id in SUPPORTED_EMBEDDING_MODEL_IDS
                    or is_model_currently_available(model_id)
                    or is_catalog_model(model_id)
                )
                and (get_model_category(model_id) != "embedding" or model_id in SUPPORTED_EMBEDDING_MODEL_IDS)
                and (get_model_category(model_id) != "chat" or supports_tools(model_id))
            ]
            assert [model["id"] for model in byo_models] == expected_byo_ids
            assert [model["id"] for model in available_models] == scoped_invocable_ids
            _assert_exact_partition(
                surface="/llm/config enabled_models",
                actual=_provider_partition(configuration["enabled_models"], "openrouter"),
                expected=openrouter_oracle.agentflow_ids,
            )
            _assert_exact_partition(
                surface="/llm/config available_chat_models",
                actual=_provider_partition(configuration["available_chat_models"], "openrouter"),
                expected=openrouter_oracle.agentflow_ids,
            )
            _assert_exact_partition(
                surface="/llm/config/model-options Model Access partition",
                actual=_model_payload_partition(option_models, "openrouter"),
                expected=openrouter_oracle.model_access_ids,
            )
            _assert_exact_partition(
                surface="/llm/config/model-options BYO partition",
                actual=_model_payload_partition(byo_models, "openrouter")
                - (set(SUPPORTED_EMBEDDING_MODEL_IDS) - openrouter_oracle.source_model_ids),
                expected=openrouter_oracle.byo_ids,
            )
            _assert_exact_partition(
                surface="/api/v1/models AgentFlow partition",
                actual=_model_payload_partition(available_models, "openrouter"),
                expected=openrouter_oracle.agentflow_ids,
            )
            assert _api_rates(option_models, "cost_per_1k_tokens_exact") == restarted_rates
            assert _api_rates(available_models, "costPer1kTokensExact") == {
                model_id: restarted_rates[model_id] for model_id in scoped_invocable_ids
            }
            assert all(
                rates is None or all(isinstance(rate, float) for rate in rates.values())
                for rates in _api_rates(option_models, "cost_per_1k_tokens").values()
            )
            assert all(
                rates is None or all(isinstance(rate, float) for rate in rates.values())
                for rates in _api_rates(available_models, "costPer1kTokens").values()
            )

            contract = _write_spa_contract(
                snapshot_id=snapshot.snapshot_id,
                configuration=configuration,
                model_options=model_options,
                available_models=available_models,
                model_ids=restarted_visible_ids,
                rates=restarted_rates,
                openrouter_oracle=openrouter_oracle,
                direct_provider_source_ids=direct_provider_source_ids,
            )
            assert contract["schema_version"] == 3
            contract_models = contract["models"]
            contract_byo_models = contract["byo_models"]
            assert isinstance(contract_models, list)
            assert isinstance(contract_byo_models, list)
            assert all(
                model["pricing_mode"] in {"rate_card", "provider_receipt", "unavailable"}
                for model in [*contract_models, *contract_byo_models]
            )
            assert (
                contract["source_hash"]
                == sha256(json.dumps(contract_models, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            )
            assert (
                contract["byo_source_hash"]
                == sha256(json.dumps(contract_byo_models, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            )
            assert contract["direct_provider_sources"] == {
                provider: {
                    "source_hash": sha256(json.dumps(sorted(source_ids), separators=(",", ":")).encode()).hexdigest(),
                    "model_ids": sorted(source_ids),
                }
                for provider, source_ids in sorted(direct_provider_source_ids.items())
            }
            contract_model_ids = frozenset(model["id"] for model in contract_models)
            for provider, source_ids in direct_provider_source_ids.items():
                _assert_exact_partition(
                    surface=f"schema-3 contract {provider} Model Access partition",
                    actual=_provider_partition(contract_model_ids, provider),
                    expected=source_ids & frozenset(restarted_visible_ids),
                )
        finally:
            restarted_service.clear()


def test_exact_partition_assertion_rejects_missing_non_laguna_model() -> None:
    non_laguna_model = "openrouter/example/non-laguna-regression-model"
    expected = frozenset({*_EXPECTED_LAGUNA_IDS, non_laguna_model})

    with pytest.raises(AssertionError, match="non-laguna-regression-model"):
        _assert_exact_partition(
            surface="mutation regression",
            actual=frozenset(_EXPECTED_LAGUNA_IDS),
            expected=expected,
        )
