"""Strict contracts for tenant-defined HTTP API integrations."""

from __future__ import annotations

import copy
from dataclasses import dataclass
import ipaddress
import re
from typing import Any, Literal, cast
from urllib.parse import urlparse
import uuid

from agentflow_core.mcp_contract import validate_header_name, validate_json_schema, validate_uuid_string
from agentflow_core.security.url_safety import UnsafeUrlError, parse_http_url
from agentflow_core.utils.validation import is_exact_str

CUSTOM_API_CONFIG_KEY = "custom_api"
CUSTOM_API_CREATED_VIA = "custom_api_integration"
CUSTOM_API_INTEGRATION_ID_PREFIX = "custom_api:"

CustomApiAuthType = Literal["api_key", "bearer", "api_key_query", "none"]
CustomApiHttpMethod = Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
CustomApiParameterLocation = Literal["path", "query"]

_AUTH_TYPES = frozenset({"api_key", "bearer", "api_key_query", "none"})
_HTTP_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})
_PARAMETER_LOCATIONS = frozenset({"path", "query"})
_IDENTIFIER_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_PATH_PARAMETER_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
_FORBIDDEN_AUTH_HEADERS = frozenset(
    {
        "connection",
        "content-length",
        "content-type",
        "host",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)


@dataclass(frozen=True, slots=True)
class CustomApiParameter:
    name: str
    location: CustomApiParameterLocation


@dataclass(frozen=True, slots=True)
class CustomApiToolConfiguration:
    integration_id: str
    operation_key: str
    method: CustomApiHttpMethod
    path: str
    parameters: tuple[CustomApiParameter, ...]
    has_request_body: bool
    input_schema: dict[str, Any]


def custom_api_storage_integration_id(integration_id: str) -> str:
    return f"{CUSTOM_API_INTEGRATION_ID_PREFIX}{validate_uuid_string(integration_id, field_name='integration_id')}"


def validate_custom_api_slug(value: Any, *, field_name: str = "slug") -> str:
    if not is_exact_str(value):
        raise ValueError(f"{field_name} must be a non-empty unpadded string")
    if len(value) > 63 or not _IDENTIFIER_RE.fullmatch(value):
        raise ValueError(f"{field_name} must be a lowercase snake_case identifier with at most 63 characters")
    return value


def validate_custom_api_operation_key(value: Any) -> str:
    return validate_custom_api_slug(value, field_name="operation key")


def validate_custom_api_base_url(value: Any) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("base_url must be a non-empty unpadded string")
    try:
        parsed = parse_http_url(value)
    except UnsafeUrlError as exc:
        raise ValueError(str(exc)) from exc
    if parsed.scheme != "https":
        raise ValueError("base_url must use https")
    if parsed.params or parsed.query or parsed.fragment:
        raise ValueError("base_url must not include params, query, or fragment")
    host = parsed.hostname or ""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ValueError("base_url must use a public DNS hostname, not an IP literal")
    return value.rstrip("/")


def validate_custom_api_auth_header(value: Any) -> str:
    header_name = validate_header_name(value, field_name="auth.header_name")
    if len(header_name) > 128:
        raise ValueError("auth.header_name must be 128 characters or fewer")
    if header_name.lower() in _FORBIDDEN_AUTH_HEADERS:
        raise ValueError(f"auth.header_name {header_name!r} is reserved and cannot carry an API key")
    return header_name


def validate_custom_api_path(value: Any) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("operation path must be a non-empty unpadded string")
    if not value.startswith("/") or value.startswith("//"):
        raise ValueError("operation path must be an absolute path beginning with one slash")
    parsed = urlparse(value)
    if parsed.scheme or parsed.netloc or parsed.params or parsed.query or parsed.fragment:
        raise ValueError("operation path must not contain a scheme, host, params, query, or fragment")
    if any(segment == ".." for segment in parsed.path.split("/")):
        raise ValueError("operation path must not contain parent-directory segments")
    return value


def validate_custom_api_auth_type(value: Any) -> CustomApiAuthType:
    if not isinstance(value, str) or value not in _AUTH_TYPES:
        raise ValueError("auth type must be api_key, bearer, api_key_query or none")
    return cast(CustomApiAuthType, value)


def build_custom_api_tool_name(slug: str, operation_key: str) -> str:
    tool_name = f"api_{validate_custom_api_slug(slug)}_{validate_custom_api_operation_key(operation_key)}"
    if len(tool_name) > 128:
        raise ValueError("generated API operation tool name exceeds 128 characters")
    return tool_name


def build_custom_api_operation_configuration(
    *,
    integration_id: str,
    operation_key: str,
    method: str,
    path: str,
    parameters: list[dict[str, Any]],
    request_body_schema: dict[str, Any] | None,
    request_body_required: bool,
) -> tuple[dict[str, Any], dict[str, Any]]:
    integration_id = validate_uuid_string(integration_id, field_name="integration_id")
    operation_key = validate_custom_api_operation_key(operation_key)
    if method not in _HTTP_METHODS:
        raise ValueError(f"operation method must be one of: {sorted(_HTTP_METHODS)}")
    normalized_method = cast(CustomApiHttpMethod, method)
    path = validate_custom_api_path(path)

    properties: dict[str, Any] = {}
    required: list[str] = []
    normalized_parameters: list[dict[str, str]] = []
    seen_names: set[str] = set()
    path_parameter_names: set[str] = set()
    for index, raw_parameter in enumerate(parameters):
        if not isinstance(raw_parameter, dict):
            raise TypeError(f"parameters[{index}] must be an object")
        extras = sorted(set(raw_parameter) - {"name", "location", "required", "schema"})
        if extras:
            raise ValueError(f"parameters[{index}] has unsupported fields: {extras}")
        name = raw_parameter.get("name")
        if not isinstance(name, str) or not _IDENTIFIER_RE.fullmatch(name):
            raise ValueError(f"parameters[{index}].name must be a lowercase snake_case identifier")
        if name in seen_names or name == "body":
            raise ValueError(f"operation parameter name {name!r} is duplicate or reserved")
        seen_names.add(name)
        location = raw_parameter.get("location")
        if not isinstance(location, str) or location not in _PARAMETER_LOCATIONS:
            raise ValueError(f"parameters[{index}].location must be 'path' or 'query'")
        parameter_schema = validate_json_schema(
            raw_parameter.get("schema"),
            field_name=f"parameters[{index}].schema",
        )
        is_required = raw_parameter.get("required")
        if not isinstance(is_required, bool):
            raise TypeError(f"parameters[{index}].required must be a boolean")
        if location == "path" and not is_required:
            raise ValueError("path parameters must be required")
        if location == "path":
            path_parameter_names.add(name)
        properties[name] = parameter_schema
        if is_required:
            required.append(name)
        normalized_parameters.append({"name": name, "location": location})

    template_parameters = set(_PATH_PARAMETER_RE.findall(path))
    if template_parameters != path_parameter_names:
        raise ValueError(
            "operation path placeholders must exactly match declared path parameters: "
            f"path={sorted(template_parameters)}, declared={sorted(path_parameter_names)}"
        )

    if request_body_schema is not None:
        properties["body"] = validate_json_schema(request_body_schema, field_name="request_body_schema")
        if request_body_required:
            required.append("body")
    elif request_body_required:
        raise ValueError("request_body_required cannot be true without request_body_schema")

    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        input_schema["required"] = required
    validate_json_schema(input_schema, field_name="operation input schema", require_object=True)

    operation_config = {
        "integration_id": integration_id,
        "operation_key": operation_key,
        "method": normalized_method,
        "path": path,
        "parameters": normalized_parameters,
        "has_request_body": request_body_schema is not None,
        "input_schema": copy.deepcopy(input_schema),
    }
    return operation_config, input_schema


def parse_custom_api_tool_configuration(configuration: dict[str, Any]) -> CustomApiToolConfiguration:
    raw = configuration.get(CUSTOM_API_CONFIG_KEY)
    if not isinstance(raw, dict):
        raise ValueError("custom API tool configuration.custom_api must be an object")
    extras = sorted(
        set(raw)
        - {"integration_id", "operation_key", "method", "path", "parameters", "has_request_body", "input_schema"}
    )
    if extras:
        raise ValueError(f"custom API tool configuration has unsupported fields: {extras}")
    integration_id = validate_uuid_string(raw.get("integration_id"), field_name="custom_api.integration_id")
    operation_key = validate_custom_api_operation_key(raw.get("operation_key"))
    method = raw.get("method")
    if not isinstance(method, str) or method not in _HTTP_METHODS:
        raise ValueError(f"custom_api.method must be one of: {sorted(_HTTP_METHODS)}")
    path = validate_custom_api_path(raw.get("path"))
    raw_parameters = raw.get("parameters")
    if not isinstance(raw_parameters, list):
        raise TypeError("custom_api.parameters must be a list")
    parameters: list[CustomApiParameter] = []
    for index, entry in enumerate(raw_parameters):
        if not isinstance(entry, dict) or set(entry) != {"name", "location"}:
            raise ValueError(f"custom_api.parameters[{index}] must contain exactly name and location")
        name = entry.get("name")
        location = entry.get("location")
        if not isinstance(name, str) or not _IDENTIFIER_RE.fullmatch(name):
            raise ValueError(f"custom_api.parameters[{index}].name is invalid")
        if not isinstance(location, str) or location not in _PARAMETER_LOCATIONS:
            raise ValueError(f"custom_api.parameters[{index}].location is invalid")
        parameters.append(CustomApiParameter(name=name, location=cast(CustomApiParameterLocation, location)))
    has_request_body = raw.get("has_request_body")
    if not isinstance(has_request_body, bool):
        raise TypeError("custom_api.has_request_body must be a boolean")
    input_schema = validate_json_schema(
        raw.get("input_schema"),
        field_name="custom_api.input_schema",
        require_object=True,
    )
    return CustomApiToolConfiguration(
        integration_id=integration_id,
        operation_key=operation_key,
        method=cast(CustomApiHttpMethod, method),
        path=path,
        parameters=tuple(parameters),
        has_request_body=has_request_body,
        input_schema=input_schema,
    )


def new_custom_api_integration_id() -> str:
    return str(uuid.uuid4())


__all__ = [
    "CUSTOM_API_CONFIG_KEY",
    "CUSTOM_API_CREATED_VIA",
    "CustomApiAuthType",
    "CustomApiToolConfiguration",
    "build_custom_api_operation_configuration",
    "build_custom_api_tool_name",
    "custom_api_storage_integration_id",
    "new_custom_api_integration_id",
    "parse_custom_api_tool_configuration",
    "validate_custom_api_auth_header",
    "validate_custom_api_auth_type",
    "validate_custom_api_base_url",
    "validate_custom_api_operation_key",
    "validate_custom_api_slug",
]


def validate_custom_api_test_config(method: str, path: str | None) -> tuple[str, str | None]:
    if method not in {"GET", "HEAD"}:
        raise ValueError("test_method must be GET or HEAD")
    if path is not None:
        path = validate_custom_api_path(path)
        if any(char in path for char in "{}\\\r\n"):
            raise ValueError("test_path must be a literal relative API path")
    return method, path


def validate_custom_api_query_param(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,127}", value):
        raise ValueError("auth_query_param must be a parameter name of up to 128 characters")
    return value
