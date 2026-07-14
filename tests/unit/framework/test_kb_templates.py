from pathlib import Path

import pytest

from app.endpoints.knowledge_bases import templates as templates_endpoint
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.knowledge import refresh as refresh_service
from framework.knowledge.kb_templates import default_kb_template_root, scan_kb_template_root
from framework.knowledge.sources.website import WebsiteIngestionError
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id


def _auth_user(tenant_name: str) -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|test"), email="test@example.com", tenant_name=tenant_name
    )


def test_bundled_kb_catalog_excludes_retired_demo_seeds() -> None:
    retired_ids = {
        "1c5c4f0b-2b6b-4e62-8b35-1d9c7e8a0001",
        "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
        "b2c3d4e5-f6a7-8901-bcde-f12345678901",
    }
    bundled_templates = scan_kb_template_root(default_kb_template_root())

    assert retired_ids.isdisjoint(template.id for template in bundled_templates)


def test_scan_file_kb_template_resolves_source_path(tmp_path: Path) -> None:
    root = tmp_path / "knowledge_bases"
    source_file = root / "seed.txt"
    template_dir = root / "seed"
    template_dir.mkdir(parents=True)
    source_file.write_text("hello", encoding="utf-8")
    (template_dir / "KB.yaml").write_text(
        """
schema_version: 1
kind: knowledge_base_template
id: c3d4e5f6-a7b8-4012-9cde-234567890123
name: Seed KB
description: Seed docs
tenants: [syncly]
agents: [MainAgent]
source:
  type: file
  path: ../seed.txt
defaults:
  tags: [seed]
  icon: book
""",
        encoding="utf-8",
    )

    [template] = scan_kb_template_root(root)
    kwargs = template.to_system_kb_kwargs("syncly")

    assert kwargs is not None
    assert kwargs["name"] == "Seed KB"
    assert kwargs["source_path"] == str(source_file.resolve())
    assert kwargs["tags"] == ["seed"]
    assert kwargs["icon"] == "book"
    assert template.to_system_kb_kwargs("other") is None


def test_dynamic_website_template_is_recipe_only(tmp_path: Path) -> None:
    root = tmp_path / "knowledge_bases"
    template_dir = root / "public_documentation"
    template_dir.mkdir(parents=True)
    (template_dir / "KB.yaml").write_text(
        """
schema_version: 1
kind: knowledge_base_template
template_only: true
name: Public Documentation
description: Website recipe
agents: [MainAgent]
source:
  type: website
  url_from: tenant.website_url
  crawl:
    max_depth: 2
    max_pages: 10
    delay_seconds: 0.5
defaults:
  icon: web-crawl
  chunking:
    strategy: html
""",
        encoding="utf-8",
    )

    [template] = scan_kb_template_root(root)

    assert template.template_only is True
    assert template.to_system_kb_kwargs("syncly") is None
    assert template.source_type == "website"


def test_template_only_recipe_still_respects_tenant_filter(tmp_path: Path) -> None:
    root = tmp_path / "knowledge_bases"
    template_dir = root / "public_documentation"
    template_dir.mkdir(parents=True)
    (template_dir / "KB.yaml").write_text(
        """
schema_version: 1
kind: knowledge_base_template
template_only: true
name: Tenant Website
description: Tenant website recipe
tenants: [syncly]
agents: [MainAgent]
source:
  type: website
  url_from: tenant.website_url
""",
        encoding="utf-8",
    )

    [template] = scan_kb_template_root(root)

    assert template.applies_to_tenant("syncly") is True
    assert template.applies_to_tenant("other") is False


@pytest.mark.asyncio
async def test_templates_endpoint_filters_template_only_recipes_by_tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    class Template:
        def __init__(self, key: str, tenants: set[str]):
            self.key = key
            self.name = key
            self.description = f"{key} recipe"
            self.agents = ("MainAgent",)
            self.source_type = "website"
            self.source = {"type": "website", "url_from": "tenant.website_url"}
            self.defaults = {}
            self.template_only = True
            self._tenants = tenants

        def applies_to_tenant(self, tenant_name: str) -> bool:
            return tenant_name in self._tenants

    monkeypatch.setattr(
        templates_endpoint,
        "load_kb_templates",
        lambda: [Template("visible", {"syncly"}), Template("hidden", {"other"})],
    )

    response = await templates_endpoint.list_knowledge_base_templates(current_user=_auth_user("syncly"))

    assert [template["key"] for template in response] == ["visible"]


def test_kb_template_requires_supported_manifest_identity(tmp_path: Path) -> None:
    root = tmp_path / "knowledge_bases"
    template_dir = root / "bad"
    template_dir.mkdir(parents=True)
    (template_dir / "KB.yaml").write_text(
        """
schema_version: 2
kind: prompt_block
name: Bad
description: Bad manifest
source:
  type: file
""",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="schema_version must be 1"):
        scan_kb_template_root(root)


def test_kb_template_rejects_coerced_manifest_field_types(tmp_path: Path) -> None:
    root = tmp_path / "knowledge_bases"
    template_dir = root / "bad_types"
    template_dir.mkdir(parents=True)
    (template_dir / "KB.yaml").write_text(
        """
schema_version: 1
kind: knowledge_base_template
name: Bad Types
description: Bad manifest
is_public: "false"
tenants: [syncly]
source:
  type: file
""",
        encoding="utf-8",
    )

    with pytest.raises(TypeError, match="is_public.*boolean"):
        scan_kb_template_root(root)

    (template_dir / "KB.yaml").write_text(
        """
schema_version: 1
kind: knowledge_base_template
name: Bad Types
description: Bad manifest
tenants: [syncly, 123]
source:
  type: file
""",
        encoding="utf-8",
    )

    with pytest.raises(TypeError, match=r"bad_types\.tenants\[1\] must be a string"):
        scan_kb_template_root(root)


@pytest.mark.parametrize(
    ("body", "error_type", "expected"),
    [
        (
            """
schema_version: 1
kind: knowledge_base_template
id: c3d4e5f6-a7b8-4012-9cde-234567890123
name: Bad Types
description: Bad manifest
tenants: syncly
source:
  type: file
""",
            TypeError,
            "bad_types.tenants must be a list of strings",
        ),
        (
            """
schema_version: 1
kind: knowledge_base_template
id: c3d4e5f6-a7b8-4012-9cde-234567890123
name: Bad Types
description: Bad manifest
tenants: [' syncly']
source:
  type: file
""",
            ValueError,
            r"bad_types\.tenants\[0\] cannot contain leading or trailing whitespace",
        ),
        (
            """
schema_version: 1
kind: knowledge_base_template
id: c3d4e5f6-a7b8-4012-9cde-234567890123
name: ' Bad Types'
description: Bad manifest
source:
  type: file
""",
            ValueError,
            "name cannot contain leading or trailing whitespace",
        ),
        (
            """
schema_version: 1
kind: knowledge_base_template
id: c3d4e5f6-a7b8-4012-9cde-234567890123
name: Bad Types
description: ' Bad manifest'
source:
  type: file
""",
            ValueError,
            "description cannot contain leading or trailing whitespace",
        ),
        (
            """
schema_version: 1
kind: knowledge_base_template
id: c3d4e5f6-a7b8-4012-9cde-234567890123
name: Bad Types
description: Bad manifest
source:
  type: ' file '
""",
            ValueError,
            "source.type cannot contain leading or trailing whitespace",
        ),
        (
            """
schema_version: 1
kind: knowledge_base_template
id: c3d4e5f6-a7b8-4012-9cde-234567890123
name: Bad Types
description: Bad manifest
defaults:
  tags: seed
source:
  type: file
""",
            TypeError,
            "bad_types.defaults.tags must be a list of strings",
        ),
        (
            """
schema_version: 1
kind: knowledge_base_template
id: c3d4e5f6-a7b8-4012-9cde-234567890123
name: Bad Types
description: Bad manifest
defaults:
  tags: [seed, seed]
source:
  type: file
""",
            ValueError,
            "bad_types.defaults.tags contains duplicate value 'seed'",
        ),
    ],
)
def test_kb_template_rejects_repaired_manifest_values(
    tmp_path: Path, body: str, error_type: type[Exception], expected: str
) -> None:
    root = tmp_path / "knowledge_bases"
    template_dir = root / "bad_types"
    template_dir.mkdir(parents=True)
    (template_dir / "KB.yaml").write_text(body, encoding="utf-8")

    with pytest.raises(error_type, match=expected):
        templates = scan_kb_template_root(root)
        for template in templates:
            template.to_system_kb_kwargs("syncly")


def test_load_kb_templates_skips_invalid_entries_by_default(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from framework.knowledge import kb_templates

    default_root = tmp_path / "empty_default"
    default_root.mkdir()
    customer_root = tmp_path / "customer_kbs"
    template_dir = customer_root / "bad"
    template_dir.mkdir(parents=True)
    (template_dir / "KB.yaml").write_text(
        """
schema_version: 2
kind: prompt_block
name: Bad
description: Bad manifest
source:
  type: file
""",
        encoding="utf-8",
    )

    warnings: list[str] = []

    def spy(message, *args, **kwargs):
        warnings.append(str(message))

    monkeypatch.setattr(kb_templates, "default_kb_template_root", lambda: default_root)
    monkeypatch.setattr(kb_templates, "extension_knowledge_base_roots", lambda: [customer_root])
    monkeypatch.setattr(kb_templates.logger, "warning", spy)

    assert kb_templates.load_kb_templates() == []
    assert any("Skipping invalid KB template" in message for message in warnings)

    with pytest.raises(ValueError, match="schema_version must be 1"):
        kb_templates.load_kb_templates(strict=True)


class _FakeVectorDB:
    def __init__(self) -> None:
        self.deleted_document_ids: list[str] = []

    async def list_documents(self) -> list[dict[str, str]]:
        return [{"document_id": "kept"}, {"document_id": "stale"}]

    async def delete_document_chunks(self, document_id: str) -> int:
        self.deleted_document_ids.append(document_id)
        return 3

    async def document_count(self) -> int:
        return 5


class _FakeWebsiteKB:
    source_type = "website"
    source_paths = ["https://example.com"]
    vector_db_type = "pgvector"
    name = "Website KB"

    def __init__(
        self,
        indexed_document_ids: set[str],
        crawl_errors: list[dict[str, str | int]] | None = None,
        *,
        initialized: bool = True,
        deleted_chunks: int = 0,
    ):
        self.id = "00000000-0000-0000-0000-000000000001"
        self._initialized = initialized
        self._tenant = None
        self._source = type("FakeWebsiteSource", (), {"crawl_errors": crawl_errors or []})()
        self.source_config = {"website": {"needs_refresh": True}}
        self.vector_db = _FakeVectorDB()
        self._last_rebuild_deleted_chunks = deleted_chunks
        self.indexed_document_ids = indexed_document_ids
        self.saved = False
        self.initialize_calls: list[bool] = []
        self.build_or_load_calls = 0

    async def initialize(self, *, load_source: bool = True) -> None:
        self.initialize_calls.append(load_source)
        self._initialized = True

    async def build_or_load(self, *, force_rebuild: bool = False) -> set[str]:
        assert force_rebuild is True
        self.build_or_load_calls += 1
        return self.indexed_document_ids

    async def get_stats(self) -> dict[str, int]:
        return {"total_chunks": 5}

    async def save_to_database(self) -> None:
        self.saved = True


@pytest.mark.asyncio
async def test_website_refresh_reports_atomic_rebuild_deletions_after_success() -> None:
    kb = _FakeWebsiteKB({"kept", "new"}, deleted_chunks=3)

    response = await refresh_service._refresh_website(kb, force_rebuild=True)
    await refresh_service._persist_website_status(kb, status="completed", clear_refresh_flags=True)

    assert response == {"documents_indexed": 2, "chunks_indexed": 5}
    assert kb.source_config["website"]["processing_status"] == "completed"
    assert "needs_refresh" not in kb.source_config["website"]
    assert kb.vector_db.deleted_document_ids == []
    assert kb.saved is True


@pytest.mark.asyncio
async def test_website_refresh_preserves_existing_index_when_recrawl_is_empty() -> None:
    kb = _FakeWebsiteKB(set())

    with pytest.raises(ValueError, match="produced no documents"):
        await refresh_service._refresh_website(kb, force_rebuild=True)

    assert kb.vector_db.deleted_document_ids == []
    assert kb.saved is False


@pytest.mark.asyncio
async def test_website_refresh_preserves_existing_index_after_ingestion_failure() -> None:
    kb = _FakeWebsiteKB({"kept"})

    async def _raise_ingestion_failure(*, force_rebuild: bool = False) -> set[str]:
        assert force_rebuild is True
        raise WebsiteIngestionError("Website renderer temporarily unavailable")

    kb.build_or_load = _raise_ingestion_failure  # type: ignore[method-assign]

    with pytest.raises(WebsiteIngestionError, match="renderer temporarily unavailable"):
        await refresh_service._refresh_website(kb, force_rebuild=True)

    assert kb.vector_db.deleted_document_ids == []
    assert kb.saved is False


@pytest.mark.asyncio
async def test_website_refresh_preserves_existing_index_after_partial_recrawl() -> None:
    kb = _FakeWebsiteKB({"kept", "new"}, crawl_errors=[{"url": "https://example.com/missing", "error": "HTTP 500"}])

    with pytest.raises(ValueError, match="encountered 1 errors"):
        await refresh_service._refresh_website(kb, force_rebuild=True)

    assert kb.source_config["website"]["needs_refresh"] is True
    assert kb.vector_db.deleted_document_ids == []
    assert kb.saved is False


@pytest.mark.asyncio
async def test_website_refresh_skips_initial_crawl_when_uninitialized() -> None:
    kb = _FakeWebsiteKB({"kept", "new"}, initialized=False)

    await refresh_service._refresh_website(kb, force_rebuild=True)

    # Single crawl: build_or_load(force_rebuild=True). initialize() must be called
    # with load_source=False so it doesn't trigger its own implicit crawl.
    assert kb.initialize_calls == [False]
    assert kb.build_or_load_calls == 1
