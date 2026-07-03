from __future__ import annotations

from collections.abc import Mapping
import json
from typing import Any
from urllib.parse import quote

import httpx

from framework.knowledge.sources.url_safety import UnsafeUrlError, assert_url_fetch_allowed
from framework.mentions.models import MentionDefinition, MentionHydrationResult, MentionOption, MentionSearchContext
from framework.mentions.providers import MentionProviderError, MentionSearchProvider
from framework.security.redaction import redact_text, redact_value

HTTP_PROVIDER_CONFIG_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["search_url_template"],
    "properties": {
        "search_url_template": {
            "type": "string",
            "description": (
                "HTTP(S) URL template. Supports {query}, {query_urlencoded}, {limit}, and {mention_type_key}."
            ),
        },
        "hydrate_url_template": {
            "type": "string",
            "description": (
                "Optional HTTP(S) URL template for hydration. Supports {ref_id}, "
                "{ref_id_urlencoded}, {ref_name}, and mention fields."
            ),
        },
        "method": {"type": "string", "enum": ["GET", "POST"], "default": "GET"},
        "headers": {"type": "object", "additionalProperties": {"type": "string"}, "default": {}},
        "timeout_seconds": {"type": "number", "minimum": 1, "maximum": 30, "default": 10},
        "body": {
            "type": "object",
            "description": "Optional JSON body template for POST search requests.",
            "additionalProperties": True,
        },
        "hydrate_body": {
            "type": "object",
            "description": "Optional JSON body template for POST hydration requests.",
            "additionalProperties": True,
        },
        "results_path": {"type": "string", "default": "data"},
        "id_path": {"type": "string", "default": "id"},
        "name_path": {"type": "string", "default": "name"},
        "subtitle_path": {"type": "string"},
        "icon_path": {"type": "string"},
        "icon_color_path": {"type": "string"},
        "metadata_path": {"type": "string"},
        "fields_path": {"type": "string"},
        "content_path": {"type": "string"},
    },
    "additionalProperties": False,
}


def _string_config(config: Mapping[str, Any], key: str, *, required: bool = False) -> str:
    value = config.get(key)
    if value is None:
        if required:
            raise MentionProviderError(f"http provider source_config.{key} is required.")
        return ""
    if not isinstance(value, str) or value != value.strip() or not value.strip():
        raise MentionProviderError(f"http provider source_config.{key} must be a non-empty string.")
    return value


def _optional_path(config: Mapping[str, Any], key: str, default: str = "") -> str:
    return _string_config({key: config.get(key, default) or default}, key) if config.get(key, default) else ""


def _method(config: Mapping[str, Any]) -> str:
    raw = config.get("method", "GET")
    if not isinstance(raw, str) or raw not in {"GET", "POST"}:
        raise MentionProviderError("http provider source_config.method must be GET or POST.")
    return raw


def _timeout(config: Mapping[str, Any]) -> float:
    raw = config.get("timeout_seconds", 10)
    if not isinstance(raw, int | float):
        raise MentionProviderError("http provider source_config.timeout_seconds must be a number.")
    timeout = float(raw)
    if timeout < 1 or timeout > 30:
        raise MentionProviderError("http provider source_config.timeout_seconds must be between 1 and 30.")
    return timeout


def _extract_path(value: Any, path: str) -> Any:
    current = value
    for segment in path.split("."):
        if not segment:
            continue
        if isinstance(current, dict):
            current = current.get(segment)
        elif isinstance(current, list):
            try:
                current = current[int(segment)]
            except (ValueError, IndexError):
                return None
        else:
            return None
    return current


def _template_fields(
    definition: MentionDefinition,
    *,
    query: str = "",
    limit: int = 10,
    ref_id: str = "",
    ref_name: str = "",
) -> dict[str, str]:
    return {
        "query": query,
        "query_urlencoded": quote(query, safe=""),
        "limit": str(limit),
        "mention_type_key": definition.key,
        "mention_type_id": definition.id,
        "ref_id": ref_id,
        "ref_id_urlencoded": quote(ref_id, safe=""),
        "ref_name": ref_name,
        "ref_name_urlencoded": quote(ref_name, safe=""),
    }


def _render_template(template: str, fields: Mapping[str, str]) -> str:
    rendered = template
    for key, value in fields.items():
        rendered = rendered.replace("{" + key + "}", value)
    return rendered


def _render_json_template(value: Any, fields: Mapping[str, str]) -> Any:
    if isinstance(value, str):
        return _render_template(value, fields)
    if isinstance(value, list):
        return [_render_json_template(item, fields) for item in value]
    if isinstance(value, dict):
        return {str(key): _render_json_template(item, fields) for key, item in value.items()}
    return value


def _headers(config: Mapping[str, Any], fields: Mapping[str, str]) -> dict[str, str]:
    raw_headers = config.get("headers", {})
    if not isinstance(raw_headers, dict):
        raise MentionProviderError("http provider source_config.headers must be an object.")
    headers: dict[str, str] = {}
    for key, value in raw_headers.items():
        if not isinstance(key, str) or key != key.strip() or not key.strip():
            raise MentionProviderError("http provider header names must be non-empty strings.")
        if not isinstance(value, str):
            raise MentionProviderError(f"http provider header {key!r} must be a string.")
        headers[key] = _render_template(value, fields)
    return headers


def _metadata(definition: MentionDefinition, row: dict[str, Any], config: Mapping[str, Any]) -> dict[str, Any]:
    metadata_path = _optional_path(config, "metadata_path")
    if metadata_path:
        raw_metadata = _extract_path(row, metadata_path)
        metadata = raw_metadata if isinstance(raw_metadata, dict) else {}
    else:
        metadata = row
    return {
        **metadata,
        "ref_system": definition.ref_config.get("system") or "dynamic",
        "ref_type": definition.ref_config.get("type") or definition.key,
        "mention_type_key": definition.key,
    }


def _row_string(row: dict[str, Any], path: str, field_name: str) -> str | None:
    value = _extract_path(row, path)
    if value in (None, ""):
        return None
    if not isinstance(value, str) or value != value.strip():
        raise MentionProviderError(
            f"http provider result {field_name} must be a string without surrounding whitespace."
        )
    return value


class HttpMentionProvider(MentionSearchProvider):
    key = "http"
    label = "HTTP endpoint"
    description = "Search and hydrate mention options from a configured HTTP JSON endpoint."
    custom_config_available = False
    config_schema = HTTP_PROVIDER_CONFIG_SCHEMA

    def validate_source_config(self, source_config: dict[str, Any]) -> None:
        _string_config(source_config, "search_url_template", required=True)
        hydrate_url = source_config.get("hydrate_url_template")
        if hydrate_url is not None:
            _string_config(source_config, "hydrate_url_template")
        _method(source_config)
        _timeout(source_config)
        _headers(source_config, {})
        for key in (
            "results_path",
            "id_path",
            "name_path",
            "subtitle_path",
            "icon_path",
            "icon_color_path",
            "metadata_path",
            "fields_path",
            "content_path",
        ):
            if source_config.get(key) is not None:
                _string_config(source_config, key)
        for key in ("body", "hydrate_body"):
            value = source_config.get(key)
            if value is not None and not isinstance(value, dict):
                raise MentionProviderError(f"http provider source_config.{key} must be an object.")

    async def search(
        self,
        definition: MentionDefinition,
        *,
        query: str,
        limit: int = 10,
        context: MentionSearchContext | None = None,
    ) -> list[MentionOption]:
        _ = context
        config = definition.source_config
        self.validate_source_config(config)
        fields = _template_fields(definition, query=query, limit=limit)
        payload = await self._request_json(
            config,
            url_template=_string_config(config, "search_url_template", required=True),
            body_key="body",
            fields=fields,
        )
        rows = self._result_rows(payload, config)
        options: list[MentionOption] = []
        for row in rows:
            option = self._option_from_row(definition, row, config)
            if option is not None:
                options.append(option)
            if len(options) >= limit:
                break
        return options

    async def hydrate(
        self,
        definition: MentionDefinition,
        *,
        ref_id: str,
        ref_name: str = "",
        ref: dict[str, Any] | None = None,
    ) -> MentionHydrationResult | None:
        config = definition.source_config
        hydrate_url_template = config.get("hydrate_url_template")
        if hydrate_url_template is None:
            return await super().hydrate(definition, ref_id=ref_id, ref_name=ref_name, ref=ref)
        self.validate_source_config(config)
        hydrate_url_template = _string_config(config, "hydrate_url_template")
        fields = _template_fields(definition, ref_id=ref_id, ref_name=ref_name)
        payload = await self._request_json(
            config,
            url_template=hydrate_url_template,
            body_key="hydrate_body",
            fields=fields,
        )
        if isinstance(payload, list):
            payload = payload[0] if payload and isinstance(payload[0], dict) else {}
        if not isinstance(payload, dict):
            return None

        fields_path = _optional_path(config, "fields_path")
        raw_fields = _extract_path(payload, fields_path) if fields_path else payload
        hydrated_fields = raw_fields if isinstance(raw_fields, dict) else payload
        content_path = _optional_path(config, "content_path")
        content_value = _extract_path(payload, content_path) if content_path else None
        content = content_value if isinstance(content_value, str) else None
        name_path = _optional_path(config, "name_path", "name") or "name"
        name = _extract_path(payload, name_path)
        return MentionHydrationResult(
            id=ref_id,
            name=str(name).strip() if name not in (None, "") else ref_name or ref_id,
            fields=hydrated_fields,
            content=content,
        )

    async def _request_json(
        self,
        config: Mapping[str, Any],
        *,
        url_template: str,
        body_key: str,
        fields: Mapping[str, str],
    ) -> Any:
        rendered_url = _render_template(url_template, fields)
        try:
            safe_url = await assert_url_fetch_allowed(rendered_url)
        except UnsafeUrlError as exc:
            raise MentionProviderError(redact_text(f"http provider URL is not allowed: {exc}")) from exc

        request_kwargs: dict[str, Any] = {
            "headers": _headers(config, fields),
            "timeout": httpx.Timeout(_timeout(config)),
        }
        method = _method(config)
        body = config.get(body_key)
        if method == "POST" and body is not None:
            request_kwargs["json"] = _render_json_template(body, fields)

        async with httpx.AsyncClient(follow_redirects=False) as client:
            try:
                response = await client.request(method, safe_url, **request_kwargs)
            except httpx.HTTPError as exc:
                raise MentionProviderError(redact_text(f"http provider request failed: {exc}")) from exc

        if 300 <= response.status_code < 400:
            raise MentionProviderError("http provider redirects are not followed.")
        if response.status_code >= 400:
            raise MentionProviderError(f"http provider returned HTTP {response.status_code}.")
        try:
            return response.json()
        except json.JSONDecodeError as exc:
            raise MentionProviderError("http provider returned non-JSON response.") from exc

    def _result_rows(self, payload: Any, config: Mapping[str, Any]) -> list[dict[str, Any]]:
        results_path = _optional_path(config, "results_path", "data") or "data"
        raw_rows = _extract_path(payload, results_path) if results_path else payload
        if isinstance(raw_rows, dict):
            raw_rows = raw_rows.get("data") or raw_rows.get("results") or raw_rows.get("items")
        if not isinstance(raw_rows, list):
            raise MentionProviderError(f"http provider response path {results_path!r} did not resolve to a list.")
        return [row for row in raw_rows if isinstance(row, dict)]

    def _option_from_row(
        self,
        definition: MentionDefinition,
        row: dict[str, Any],
        config: Mapping[str, Any],
    ) -> MentionOption | None:
        id_path = _optional_path(config, "id_path", "id") or "id"
        name_path = _optional_path(config, "name_path", "name") or "name"
        option_id = _row_string(row, id_path, "id")
        name = _row_string(row, name_path, "name")
        if option_id is None or name is None:
            return None
        subtitle_path = _optional_path(config, "subtitle_path")
        icon_path = _optional_path(config, "icon_path")
        icon_color_path = _optional_path(config, "icon_color_path")
        subtitle = _row_string(row, subtitle_path, "subtitle") if subtitle_path else None
        icon = _row_string(row, icon_path, "icon") if icon_path else None
        icon_color = _row_string(row, icon_color_path, "icon_color") if icon_color_path else None
        return MentionOption(
            id=option_id,
            name=name,
            subtitle=subtitle,
            icon=icon or definition.icon,
            icon_color=icon_color or definition.icon_color,
            metadata=redact_value(_metadata(definition, row, config)),
        )
