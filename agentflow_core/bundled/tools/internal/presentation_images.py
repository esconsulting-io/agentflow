"""Import approved tenant imagery into the active conversation."""

from typing import Annotated, Any
from urllib.parse import urlsplit
from uuid import UUID

import aiohttp
from pydantic import Field

from agentflow_core import ToolRuntimeContext, tool
from agentflow_core.attachments import ingest_bytes
from agentflow_core.database import icon_store
from agentflow_core.database.connection import tenant_session_scope
from agentflow_core.exceptions import ToolError
from agentflow_core.first_party.brand import media
from agentflow_core.first_party.brand.brand_profile_service import get_brand_profile
from agentflow_core.security.url_safety import PublicNetworkResolver, fetch_text_with_safe_redirects
from agentflow_core.settings.tenant_config_store import get_brand_assets
from agentflow_core.utils.http_client import create_http_session


async def brand_sources() -> dict[str, dict[str, str]]:
    assets = await get_brand_assets()
    profile = await get_brand_profile()
    candidates = {
        "favicon": assets.get("favicon_url"),
        "logo": assets.get("logo_url"),
        "icon": assets.get("icon_url"),
        "hero": profile.get("hero_image_url"),
    }
    sources = {
        name: {"url": url} for name, url in candidates.items() if isinstance(url, str) and url.startswith("https://")
    }
    for item in (profile.get("design_tokens") or {}).get("website_images", []):
        url = item["url"]
        if url.startswith("https://") and url not in candidates.values():
            sources[url] = {"label": item["label"], "url": url}
    return sources


@tool(
    label="Find presentation images",
    description="List brand images, presentation references, uploads and custom tenant icons. No web search.",
    group="Agent Capabilities",
    icon="image",
    auth="service",
    supports_async=False,
    cache="never",
    side_effects="none",
)
async def find_presentation_images(*, runtime: ToolRuntimeContext) -> dict[str, Any]:
    tenant = runtime.identity.tenant_id
    if not tenant:
        raise ToolError("An authenticated tenant is required.", tool_name="find_presentation_images")
    async with tenant_session_scope(None) as session:
        icons = await icon_store.list_icons(session)
    sources = await brand_sources()
    uploads = await media.list_uploads(tenant)
    return {
        "brand": {key: item.get("label", item["url"]) for key, item in sources.items()},
        "uploads": [name for name in uploads if not name.startswith(("fonts/", "presentations/", "templates/"))],
        "templates": [name for name in uploads if name.startswith("templates/")],
        "references": [name for name in uploads if name.startswith("presentations/")],
        "icons": {f"icon:{key}": label for key, label in icons},
    }


async def _read_image(tenant: str, source: str) -> bytes:
    if source.startswith("icon:"):
        async with tenant_session_scope(None) as session:
            png = await icon_store.read_icon_png(session, UUID(source[5:]))
        if not png:
            raise ValueError("Unknown icon")
        return png
    if "/" in source and not source.startswith("https://"):
        return await media.read_upload(tenant, source)
    item = (await brand_sources()).get(source)
    if not item:
        raise ValueError("Unknown source")
    url = item["url"]
    async with create_http_session(
        timeout=aiohttp.ClientTimeout(total=12), connector=aiohttp.TCPConnector(resolver=PublicNetworkResolver())
    ) as session:
        result = await fetch_text_with_safe_redirects(
            session, url, allowed_netlocs={urlsplit(url).netloc}, max_response_bytes=media.MAX_BYTES, timeout=12
        )
    return result.body


@tool(
    label="Import presentation image",
    description="Attach a brand key, upload or custom icon from find_presentation_images. Returns OPF image src.",
    group="Agent Capabilities",
    icon="image",
    auth="service",
    supports_async=False,
    cache="never",
    parallel_safe=False,
)
async def import_presentation_image(
    source: Annotated[
        str,
        Field(
            min_length=1,
            max_length=2048,
            description="Exact template artwork key, brand key, icon key or upload. "
            "Use brand keys verbatim, without a brand: prefix.",
        ),
    ],
    *,
    runtime: ToolRuntimeContext,
) -> dict[str, Any]:
    identity = runtime.identity
    conversation = runtime.conversation.conversation_id
    if not conversation or not identity.agent_id or not identity.user_id or not identity.tenant_id:
        raise ToolError("An authenticated conversation is required.", tool_name="import_presentation_image")
    try:
        data = await _read_image(identity.tenant_id, source)
        data, ext = media.prepare_image(data)
    except (aiohttp.ClientError, OSError, ValueError) as exc:
        raise ToolError(
            media.IMAGE_ERROR,
            tool_name="import_presentation_image",
        ) from exc
    stored = await ingest_bytes(
        content_bytes=data,
        filename=f"presentation-image.{ext}",
        content_type=f"image/{ext}",
        agent_id=identity.agent_id,
        conversation_id=conversation,
        tenant=identity.tenant_id,
        source="presentation_image",
        uploaded_by_user_id=identity.user_id,
    )
    return {"src": "file:" + stored["file_id"]}
