from __future__ import annotations

import pytest

from agentflow_core.mcp_contract import validate_streamable_http_endpoint
import agentflow_core.provider_catalog.mcp_catalog as mcp_catalog
from agentflow_core.provider_catalog.mcp_catalog import get_mcp_catalog_manifest, list_mcp_catalog_manifests


def test_mcp_catalog_has_expected_candidate_set_and_stable_order() -> None:
    catalog_ids = [item.catalog_id for item in list_mcp_catalog_manifests()]

    assert set(catalog_ids) == {
        "amplitude",
        "asana",
        "atlassian",
        "datadog",
        "figma",
        "hubspot",
        "linear",
        "metabase",
        "notion",
        "posthog",
        "snowflake",
        "unleash",
        "x_api",
    }
    assert catalog_ids == sorted(catalog_ids)


def test_mcp_catalog_uses_one_manifest_file_per_provider() -> None:
    manifest_dir = mcp_catalog.MCP_CATALOG_MANIFESTS_DIR
    manifest_files = sorted(path for path in manifest_dir.glob("*.yaml"))

    assert manifest_files
    assert {path.stem for path in manifest_files} == {item.catalog_id for item in list_mcp_catalog_manifests()}


def test_mcp_catalog_loads_manifests_lazily_and_fails_on_access(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    mcp_catalog._get_mcp_catalog_manifests.cache_clear()
    monkeypatch.setattr(mcp_catalog, "MCP_CATALOG_MANIFESTS_DIR", tmp_path)

    with pytest.raises(ValueError, match="MCP catalog must include at least one manifest"):
        list_mcp_catalog_manifests()

    mcp_catalog._get_mcp_catalog_manifests.cache_clear()


def test_mcp_catalog_uses_canonical_provider_display_names() -> None:
    assert get_mcp_catalog_manifest("datadog").display_name == "Datadog"
    assert get_mcp_catalog_manifest("hubspot").display_name == "HubSpot"
    assert get_mcp_catalog_manifest("posthog").display_name == "PostHog"
    assert get_mcp_catalog_manifest("snowflake").display_name == "Snowflake"


def test_mcp_catalog_installable_entries_fit_current_runtime_contract() -> None:
    for manifest in list_mcp_catalog_manifests():
        if not manifest.installable:
            continue
        assert manifest.transport == "streamable_http"
        assert manifest.auth_type in {"oauth", "static_headers"}
        assert manifest.endpoint_url is not None
        assert validate_streamable_http_endpoint(manifest.endpoint_url) == manifest.endpoint_url
        assert manifest.server_name is not None
        assert manifest.next_action in {"oauth", "static_headers"}


def test_mcp_catalog_keeps_blocked_and_unsupported_entries_non_installable() -> None:
    blocked = {"metabase"}
    unsupported = {"snowflake", "unleash"}

    for catalog_id in blocked:
        manifest = get_mcp_catalog_manifest(catalog_id)
        assert manifest is not None
        assert manifest.status == "blocked"
        assert manifest.next_action == "blocked"
        assert manifest.installable is False
        assert manifest.endpoint_url is None

    for catalog_id in unsupported:
        manifest = get_mcp_catalog_manifest(catalog_id)
        assert manifest is not None
        assert manifest.status == "unsupported"
        assert manifest.next_action == "unsupported"
        assert manifest.installable is False
        assert manifest.endpoint_url is None


def test_mcp_catalog_records_validation_notes_and_official_sources() -> None:
    for manifest in list_mcp_catalog_manifests():
        assert manifest.source_urls
        assert all(url.startswith("https://") for url in manifest.source_urls)
        assert manifest.icon is not None
        assert manifest.icon.startswith("https://")
        assert manifest.validation_notes
        assert manifest.read_write_notes


def test_catalog_rejects_duplicate_yaml_fields(monkeypatch, tmp_path):
    source = (mcp_catalog.MCP_CATALOG_MANIFESTS_DIR / "linear.yaml").read_text()
    (tmp_path / "linear.yaml").write_text(source + "\nsummary: silently replaced summary\n")
    monkeypatch.setattr(mcp_catalog, "MCP_CATALOG_MANIFESTS_DIR", tmp_path)
    with pytest.raises(ValueError, match="Duplicate MCP catalog field"):
        mcp_catalog._load_mcp_catalog_manifests()
