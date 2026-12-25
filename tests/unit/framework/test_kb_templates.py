from pathlib import Path

import pytest

from agentflow_core import content_paths
from agentflow_core.app.endpoints.knowledge_bases import templates as templates_endpoint
from agentflow_core.batch import refresh as refresh_service
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.knowledge.kb_templates import default_kb_template_root, scan_kb_template_root
from agentflow_core.knowledge.sources.website import WebsiteIngestionError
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
tenants: [contoso]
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
    kwargs = template.to_system_kb_kwargs("contoso")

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
    assert template.to_system_kb_kwargs("contoso") is None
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
tenants: [contoso]
agents: [MainAgent]
source:
  type: website
  url_from: tenant.website_url
""",
        encoding="utf-8",
    )

    [template] = scan_kb_template_root(root)

    assert template.applies_to_tenant("contoso") is True
    assert template.applies_to_tenant("other") is False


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
        lambda: [Template("visible", {"contoso"}), Template("hidden", {"other"})],
    )

    response = await templates_endpoint.list_knowledge_base_templates(current_user=_auth_user("contoso"))

    assert [template.key for template in response] == ["visible"]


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
tenants: [contoso]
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
tenants: [contoso, 123]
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
tenants: contoso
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
tenants: [' contoso']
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
            template.to_system_kb_kwargs("contoso")


def test_load_kb_templates_raises_on_an_invalid_entry(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from agentflow_core.knowledge import kb_templates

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

    monkeypatch.setattr(kb_templates, "default_kb_template_root", lambda: default_root)
    monkeypatch.setattr(content_paths, "extension_content_roots", lambda _kind: [customer_root])

    with pytest.raises(ValueError, match="schema_version must be 1"):
        kb_templates.load_kb_templates()


def test_kb_template_composition_keeps_first_definition_and_adds_extension_entries(monkeypatch, tmp_path):
    from agentflow_core.content_sources import ContentCollisionError
    from agentflow_core.knowledge import kb_templates

    roots = {layer: tmp_path / layer / "knowledge_bases" for layer in ("base", "framework", "extension")}
    for layer, name in (
        ("base", "shared"),
        ("framework", "shared"),
        ("extension", "shared"),
        ("extension", "additional"),
    ):
        directory = roots[layer] / name
        directory.mkdir(parents=True)
        (directory / "KB.yaml").write_text(
            f"schema_version: 1\nkind: knowledge_base_template\ntemplate_only: true\nname: {layer} {name}\n"
            f"description: {layer} body\nsource:\n  type: website\n  url: https://example.com\n",
            encoding="utf-8",
        )
    monkeypatch.setattr(content_paths, "base_content_roots", lambda _kind: [roots["base"]])
    extensions = [roots["extension"]]
    monkeypatch.setattr(content_paths, "extension_content_roots", lambda _kind: extensions)
    monkeypatch.setattr(kb_templates, "default_kb_template_root", lambda: roots["framework"])
    assert {template.key: template.description for template in kb_templates.load_kb_templates()} == {
        "shared": "base body",
        "additional": "extension body",
    }
    another = tmp_path / "another" / "additional"
    another.mkdir(parents=True)
    (another / "KB.yaml").write_text((roots["extension"] / "additional" / "KB.yaml").read_text(), encoding="utf-8")
    extensions.append(another.parent)
    with pytest.raises(ContentCollisionError, match="Duplicate extension KB template 'additional'"):
        kb_templates.load_kb_templates()


class _FakeVectorDB:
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
        *,
        initialized: bool = True,
    ):
        self.id = "00000000-0000-0000-0000-000000000001"
        self._initialized = initialized
        self._tenant = None
        self.source_config = {"website": {"needs_refresh": True}}
        self.vector_db = _FakeVectorDB()
        self.indexed_document_ids = indexed_document_ids
        self.initialize_calls = 0
        self.build_or_load_calls = 0
        self._last_build_chunk_count = None

    async def initialize(self) -> None:
        self.initialize_calls += 1
        self._initialized = True

    async def build_or_load(
        self, *, force_rebuild: bool = False, allow_partial_website_crawl: bool = False
    ) -> set[str]:
        assert force_rebuild is True
        self.build_or_load_calls += 1
        return self.indexed_document_ids


async def test_website_refresh_completes_after_nonempty_build() -> None:
    kb = _FakeWebsiteKB({"kept", "new"})

    response = await refresh_service._refresh_website(kb, force_rebuild=True)

    assert response == {"documents_indexed": 2, "chunks_indexed": 5}


async def test_website_refresh_preserves_existing_index_when_recrawl_is_empty() -> None:
    kb = _FakeWebsiteKB(set())

    with pytest.raises(ValueError, match="produced no documents"):
        await refresh_service._refresh_website(kb, force_rebuild=True)


async def test_website_refresh_preserves_existing_index_after_ingestion_failure() -> None:
    kb = _FakeWebsiteKB({"kept"})

    async def _raise_ingestion_failure(
        *, force_rebuild: bool = False, allow_partial_website_crawl: bool = False
    ) -> set[str]:
        assert force_rebuild is True
        raise WebsiteIngestionError("no website HTML content found")

    kb.build_or_load = _raise_ingestion_failure  # type: ignore[method-assign]

    with pytest.raises(WebsiteIngestionError, match="no website HTML content found"):
        await refresh_service._refresh_website(kb, force_rebuild=True)


async def test_website_refresh_skips_initial_crawl_when_uninitialized() -> None:
    kb = _FakeWebsiteKB({"kept", "new"}, initialized=False)

    await refresh_service._refresh_website(kb, force_rebuild=True)

    # Single crawl: initialize() opens the runtime and build_or_load(force_rebuild=True) crawls.
    assert kb.initialize_calls == 1
    assert kb.build_or_load_calls == 1
