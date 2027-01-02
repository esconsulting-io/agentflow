"""Tenant-owned static TrueType faces shared by OpenPresentation previews and exports."""

import asyncio
from base64 import b64encode
from hashlib import sha256
from io import BytesIO
import re
from struct import error as StructError
from typing import Any
from urllib.parse import urlencode

import aiohttp
from botocore.exceptions import BotoCoreError, ClientError
from pydantic import BaseModel
import tinycss2
from tinycss2 import ast

from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.url_safety import PublicNetworkResolver, fetch_text_with_safe_redirects
from agentflow_core.storage.s3_service import build_s3_key, get_s3_service
from agentflow_core.utils.http_client import create_http_session

logger = get_logger()
MAX_FONT = 2 * 1024 * 1024
PREFIX = build_s3_key("attachments", "brand-media", "fonts") + "/"
FONT_ERROR = "Choose a static TrueType font up to 2 MB that permits editable embedding."


class Face(BaseModel):
    family: str
    weight: int
    italic: bool
    data: str


def _inspect(data: bytes, *, public: bool = False) -> tuple[str, int, bool]:
    from fontTools.ttLib import (  # noqa: PLC0415  # LAYER-1[optional-sdk]: load only for font inspection
        TTFont,
        TTLibError,
    )

    if len(data) > MAX_FONT or not data.startswith(b"\x00\x01\x00"):
        raise ValueError(FONT_ERROR)
    try:
        with TTFont(BytesIO(data)) as font:
            names = font["name"]
            os2: Any = font["OS/2"]
            family = names.getBestFamilyName()
            if not family or not re.fullmatch(r"[\w .-]{1,64}", family) or "glyf" not in font or "fvar" in font:
                raise ValueError(FONT_ERROR)
            if os2.fsType & ~0x108 or not 1 <= os2.usWeightClass <= 1000 or not font.getBestCmap():
                raise ValueError(FONT_ERROR)
            if (
                public
                and "openfontlicense.org" not in (names.getDebugName(14) or "").lower()
                and "scripts.sil.org/ofl" not in (names.getDebugName(14) or "").lower()
            ):
                raise ValueError("No verified open font license")
            return family, os2.usWeightClass, bool(os2.fsSelection & 1)
    except (TTLibError, StructError, KeyError, IndexError, AssertionError, UnicodeError, OSError) as exc:
        raise ValueError(FONT_ERROR) from exc


async def store(tenant: str, data: bytes, *, expected: str | None = None) -> str:
    family, weight, italic = _inspect(data, public=expected is not None)
    if expected is not None and family.casefold() != expected.casefold():
        raise ValueError("Font family mismatch")
    label = f"{family}-{weight}{'-italic' if italic else ''}.ttf"
    name = f"{sha256(label.encode()).hexdigest()}-{label}"
    storage = get_s3_service(tenant)
    if expected is None:
        await storage.upload_bytes(data, "attachments", "brand-media", "fonts", name, content_type="font/ttf")
    else:
        await storage.upload_bytes_if_absent(data, PREFIX + name, content_type="font/ttf")
    return "fonts/" + name


async def faces(tenant: str, families: list[str], *, limit: int = 8) -> list[Face]:
    if not families:
        return []
    storage = get_s3_service(tenant)
    rows = await storage.list_files(prefix=PREFIX, max_keys=64)
    requested = {name.casefold() for name in families}
    keys = []
    for row in rows:
        label = row["key"].removeprefix(PREFIX)[65:]
        family = re.sub(r"-\d+(-italic)?\.ttf$", "", label)
        if family.casefold() in requested:
            keys.append(row["key"])

    async def read(key: str) -> Face:
        data = await storage.download_bytes(key, max_bytes=MAX_FONT)
        family, weight, italic = _inspect(data)
        return Face(family=family, weight=weight, italic=italic, data=b64encode(data).decode("ascii"))

    return list(await asyncio.gather(*(read(key) for key in keys[:limit])))


def font_sources(css: str) -> dict[str, list[str]]:
    """Extract declared font URLs. Website URLs are evidence, never implicit redistribution rights."""
    sources: dict[str, list[str]] = {}
    for rule in tinycss2.parse_stylesheet(css, skip_comments=True, skip_whitespace=True):
        if not isinstance(rule, ast.AtRule) or rule.lower_at_keyword != "font-face" or not rule.content:
            continue
        fields = {
            item.lower_name: item.value
            for item in tinycss2.parse_declaration_list(rule.content)
            if isinstance(item, ast.Declaration)
        }
        family = tinycss2.serialize(fields.get("font-family", [])).strip().strip("'\x22")
        for token in fields.get("src", []):
            if isinstance(token, ast.URLToken):
                url = token.value
            elif isinstance(token, ast.FunctionBlock) and token.lower_name == "url":
                url = tinycss2.serialize(token.arguments).strip().strip("'\x22")
            else:
                continue
            if family and url and not url.startswith("data:"):
                sources.setdefault(family, []).append(url)
    return sources


async def sync_fonts(tenant: str | None, families: dict[str, list[str]]) -> None:
    """Resolve at most two detected families, never arbitrary URLs from a website."""
    if not tenant or not families:
        return

    async def fetch(session: aiohttp.ClientSession, url: str, host: str) -> bytes:
        response = await fetch_text_with_safe_redirects(
            session, url, allowed_netlocs={host}, max_redirects=0, max_response_bytes=MAX_FONT, timeout=6
        )
        return response.body

    async def resolve(session: aiohttp.ClientSession, family: str, weights: list[str]) -> None:
        extras = sorted({w for w in weights if re.fullmatch("[1-9]00", w)} - {"400", "700"})
        requested = sorted(["400", "700", *extras[:2]])
        query = urlencode({"family": family + ":wght@" + ";".join(requested)})
        css = await fetch(session, "https://fonts.googleapis.com/css2?" + query, "fonts.googleapis.com")
        urls = font_sources(css.decode()).get(family, [])
        for url in dict.fromkeys(urls[:4]):
            if url.startswith("https://fonts.gstatic.com/") and url.endswith(".ttf"):
                await store(tenant, await fetch(session, url, "fonts.gstatic.com"), expected=family)

    try:
        async with (
            asyncio.timeout(15),
            create_http_session(connector=aiohttp.TCPConnector(resolver=PublicNetworkResolver())) as session,
        ):
            for family, weights in list(families.items())[:2]:
                try:
                    await resolve(session, family, weights)
                except (ValueError, aiohttp.ClientError, OSError) as exc:
                    logger.info(
                        "No eligible desktop font", event="brand.font_unavailable", data={"reason": type(exc).__name__}
                    )
    except (TimeoutError, BotoCoreError, ClientError) as exc:
        logger.warning("Optional font sync failed", event="brand.font_sync_failed", data={"reason": type(exc).__name__})
