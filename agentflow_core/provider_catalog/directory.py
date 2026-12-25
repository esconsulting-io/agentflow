"""Status-free connection and MCP directory; the prompt block owns its tenant cache."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Literal, cast

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.mcp_contract import McpServerRecord
from agentflow_core.provider_catalog.integrations import CONNECTION_PROVIDERS
from agentflow_core.provider_catalog.mcp_catalog import list_mcp_catalog_manifests
from agentflow_core.ui_icon_contract import UI_ICON_KEYS

IntegrationFamily = Literal["connection", "mcp"]


@dataclass(frozen=True, slots=True)
class DirectoryEntry:
    entry_id: str
    family: IntegrationFamily
    display_name: str
    summary: str
    topic: str
    keywords: tuple[str, ...]
    icon: str
    logo_url: str | None
    owner: Literal["user", "workspace"]
    capabilities: tuple[str, ...]
    capability_labels: tuple[str, ...]
    provider_id: str | None
    server_id: str | None
    service: str | None
    catalog_id: str | None
    auth_type: str | None

    def __post_init__(self) -> None:
        if self.family == "connection" and (self.provider_id is None or self.server_id is not None):
            raise ValueError("Connection directory entries require a provider id and no MCP server id")
        if self.family == "mcp" and self.provider_id is not None:
            raise ValueError("MCP directory entries cannot name a Connections provider")
        if len(self.capabilities) != len(self.capability_labels):
            raise ValueError("Every integration capability requires one human label")
        if self.icon not in UI_ICON_KEYS:
            raise ValueError(f"Unknown integration directory icon {self.icon!r}")

    def to_wire(self) -> dict:
        fields = asdict(self)
        for private in ("service", "catalog_id", "auth_type", "keywords"):
            fields.pop(private)
        fields["capability_labels"] = dict(zip(self.capabilities, self.capability_labels, strict=True))
        return fields


async def get_integration_directory(
    session: AsyncSession, *, include_installed_alternatives: bool = False
) -> tuple[DirectoryEntry, ...]:
    """One tenant query; suggestions prefer Connections over the same explicit service.

    Concrete actions may include installed MCP alternatives. Suppressed, uninstalled catalog entries stay hidden.
    """
    entries: list[DirectoryEntry] = []
    preferred_services: set[str] = set()
    for provider in CONNECTION_PROVIDERS.values():
        spec = provider.connection
        if spec is None:
            raise ValueError(f"Connection provider {provider.provider_id!r} has no connection specification")
        service = cast(str, provider.service)
        preferred_services.add(service)
        entries.append(
            DirectoryEntry(
                entry_id=f"connection:{provider.provider_id}",
                family="connection",
                display_name=provider.display_name,
                summary=cast(str, provider.summary),
                topic=cast(str, provider.topic),
                keywords=provider.keywords,
                icon=spec.icon,
                logo_url=None,
                owner="user",
                capabilities=provider.capabilities,
                capability_labels=provider.capability_labels,
                provider_id=provider.provider_id,
                server_id=None,
                service=service,
                catalog_id=None,
                auth_type="oauth",
            )
        )
    manifests = {manifest.catalog_id: manifest for manifest in list_mcp_catalog_manifests()}
    servers = (
        (
            await session.execute(
                sa.text("""
        SELECT id, display_name, description, icon, auth_type, directory_topic, catalog_id, endpoint_url
        FROM mcp_servers WHERE available ORDER BY id
    """)
            )
        )
        .mappings()
        .all()
    )
    installed: set[str] = set()
    for server in servers:
        manifest = manifests.get(server["catalog_id"])
        if manifest is not None and manifest.endpoint_url != server["endpoint_url"]:
            manifest = None
        if manifest is not None:
            installed.add(manifest.catalog_id)
            if manifest.service in preferred_services and not include_installed_alternatives:
                continue
        server_id = str(server["id"])
        icon = server["icon"] if server["icon"] in UI_ICON_KEYS else "plug-2"
        summary = manifest.summary if manifest is not None else server["description"]
        if summary is None:
            summary = "Use tools provided by this server."
        entries.append(
            DirectoryEntry(
                entry_id=f"mcp:{manifest.catalog_id if manifest is not None else server_id}",
                family="mcp",
                display_name=server["display_name"],
                summary=summary,
                topic=manifest.topic if manifest is not None else server["directory_topic"],
                keywords=manifest.keywords if manifest is not None else (),
                icon=icon,
                logo_url=server["icon"] if server["icon"] is not None and server["icon"] not in UI_ICON_KEYS else None,
                owner="user" if server["auth_type"] == "oauth" else "workspace",
                capabilities=(),
                capability_labels=(),
                provider_id=None,
                server_id=server_id,
                service=manifest.service if manifest is not None else None,
                catalog_id=manifest.catalog_id if manifest is not None else None,
                auth_type=server["auth_type"],
            )
        )
    for manifest in manifests.values():
        if not manifest.installable or manifest.catalog_id in installed or manifest.service in preferred_services:
            continue
        entries.append(
            DirectoryEntry(
                entry_id=f"mcp:{manifest.catalog_id}",
                family="mcp",
                display_name=manifest.display_name,
                summary=manifest.summary,
                topic=manifest.topic,
                keywords=manifest.keywords,
                icon="plug-2",
                logo_url=manifest.icon,
                owner="user" if manifest.auth_type == "oauth" else "workspace",
                capabilities=(),
                capability_labels=(),
                provider_id=None,
                server_id=None,
                service=manifest.service,
                catalog_id=manifest.catalog_id,
                auth_type=manifest.auth_type,
            )
        )
    return tuple(sorted(entries, key=lambda entry: (entry.topic, entry.display_name.casefold(), entry.entry_id)))


async def record_catalog_install(*, server_id: str, catalog_id: str, session: AsyncSession) -> None:
    """Record explicit provenance in the catalog installation transaction."""
    manifest = next(manifest for manifest in list_mcp_catalog_manifests() if manifest.catalog_id == catalog_id)
    await session.execute(
        sa.text("""
        UPDATE mcp_servers SET catalog_id = CASE WHEN endpoint_url = :endpoint THEN :catalog_id ELSE NULL END
        WHERE id = :server_id
        """),
        {"server_id": server_id, "catalog_id": catalog_id, "endpoint": manifest.endpoint_url},
    )


def directory_entry_id_for_server(server: McpServerRecord) -> str:
    for manifest in list_mcp_catalog_manifests():
        if manifest.catalog_id == server.catalog_id and manifest.endpoint_url == server.endpoint_url:
            return f"mcp:{manifest.catalog_id}"
    return f"mcp:{server.id}"
