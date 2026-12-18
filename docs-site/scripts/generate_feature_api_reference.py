#!/usr/bin/env python3
"""Generate concise Mintlify operation pages for the complete public AgentFlow API."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re

from public_operation_policy import public_spec

ROOT = Path(__file__).resolve().parents[1]
SPEC_PATH = ROOT / "openapi.json"
HTTP_METHODS = ("get", "post", "put", "patch", "delete")


@dataclass(frozen=True)
class Group:
    key: str
    prefixes: tuple[str, ...]


GROUPS = (
    Group("guardrails", ("/api/v1/guardrails", "/api/v1/agents/{agent_id}/guardrails")),
    Group(
        "prompt-builder",
        (
            "/api/v1/agents/{agent_id}/prompt-blocks",
            "/api/v1/agents/new-agent-template/prompt-blocks",
            "/api/v1/agents/preview",
        ),
    ),
    Group(
        "tools",
        (
            "/api/v1/tools",
            "/api/v1/tool-system-values",
            "/api/v1/agents/{agent_id}/tools",
        ),
    ),
    Group("toolkits", ("/api/v1/toolkits",)),
    Group("mentions", ("/api/v1/mention-types", "/api/v1/mentions", "/api/v1/agents/{agent_id}/mention-types")),
    Group(
        "artifacts",
        (
            "/api/v1/artifacts",
            "/api/v1/artifact-types",
            "/api/v1/artifact-views",
            "/api/v1/agents/{agent_id}/artifact-types",
        ),
    ),
    Group("mcp", ("/api/v1/mcp", "/api/v1/agent-mcp-connections", "/api/v1/agents/{agent_id}/mcp-server")),
    Group(
        "integrations", ("/api/v1/integrations", "/api/v1/integration-actions", "/api/v1/agents/{agent_id}/integration")
    ),
)

TAG_TARGETS = {
    "Agents": "Agents",
    "agents": "Agents",
    "agent-management": "Agents",
    "agent-execution": "Agents",
    "agent-capabilities": "Agents",
    "manifests": "Agents",
    "Sub-Agents": "Sub-agents",
    "agent-conversations": "Conversations",
    "conversations": "Conversations",
    "conversation-topics": "Conversations",
    "context-blocks": "Context Blocks",
    "prompt-blocks": "Prompt Blocks",
    "guardrails": "Guardrails",
    "Tools": "Tools",
    "tools": "Tools",
    "toolkits": "Toolkits",
    "Artifacts": "Artifacts",
    "artifacts": "Artifacts",
    "Artifact Types": "Artifacts",
    "artifact-types": "Artifacts",
    "mention-types": "Mentions",
    "agent-mcp-server": "MCP Servers",
    "mcp-connections": "MCP Servers",
    "mcp-oauth": "MCP Servers",
    "mcp-servers": "MCP Servers",
    "integrations": "Integrations",
    "integration-actions": "Integrations",
    "connections": "Connections",
    "connections-oauth": "Connections",
    "knowledge-bases": "Knowledge Bases",
    "knowledge-base-operations": "Knowledge Base Operations",
    "documents": "Documents",
    "files": "Documents",
    "attachments": "Agent Attachments",
    "universal-attachments": "Attachments",
    "Memory": "Memory",
    "approvals": "Approvals",
    "questions": "Questions",
    "runs": "Runs",
    "delegation-events": "Delegation Events",
    "skills": "Skills",
    "batches": "Batches",
    "Decisions": "Decisions",
    "Settings": "Settings",
    "tenant": "Tenant Settings",
    "llm": "Models and Providers",
    "brand": "Brand",
    "icons": "Icons",
    "Catalog": "Catalog",
    "resource-drafts": "Resource Drafts",
    "auth": "Auth",
    "slack": "Slack",
    "slack-user-link": "Slack",
    "admin-slack": "Slack Administration",
    "teams": "Teams",
    "Agent Lab": "Agent Lab",
    "Agent Lab datasets": "Agent Lab",
    "Agent Lab evaluations": "Agent Lab",
    "Agent Lab source changes": "Agent Lab",
    "Evaluations": "Evaluations",
    "Evaluation datasets": "Evaluations",
    "admin-usage": "Usage",
    "admin-budget": "Budgets",
    "admin-scopes": "Admin Scopes",
    "scopes": "Admin Scopes",
    "admin": "Administration",
    "cancellation": "Cancellation",
    "meta": "Product Metadata",
    "system": "System",
    "wiki": "Wiki",
    "vapi": "Voice",
}

FULL_API_ORDER = [
    "Overview",
    "System",
    "Auth",
    "Product Metadata",
    "Catalog",
    "Agents",
    "Sub-agents",
    "Runs",
    "Delegation Events",
    "Guardrails",
    "Prompt Blocks",
    "Prompt Builder",
    "Context Blocks",
    "Tools",
    "Toolkits",
    "MCP Servers",
    "Integrations",
    "Connections",
    "Mentions",
    "Skills",
    "Artifacts",
    "Resource Drafts",
    "Knowledge Bases",
    "Knowledge Base Operations",
    "Documents",
    "Agent Attachments",
    "Attachments",
    "Conversations",
    "Memory",
    "Approvals",
    "Questions",
    "Batches",
    "Decisions",
    "Settings",
    "Tenant Settings",
    "Models and Providers",
    "Brand",
    "Icons",
    "Slack",
    "Slack Administration",
    "Teams",
    "Agent Lab",
    "Evaluations",
    "Cancellation",
    "Usage",
    "Budgets",
    "Admin Scopes",
    "Administration",
    "Wiki",
    "Voice",
]


def _frontmatter_value(path: Path, key: str) -> str | None:
    match = re.search(rf"(?m)^{re.escape(key)}:\s*(.+?)\s*$", path.read_text())
    if match is None:
        return None
    return match.group(1).strip().strip('"').strip("'")


def _prune_stale_operations(published: set[tuple[str, str]]) -> set[str]:
    """Delete operation pages whose ``api:`` pair is no longer in the public spec."""
    removed: set[str] = set()
    api_root = ROOT / "api-reference"
    for page in sorted(api_root.glob("**/*.mdx")):
        value = _frontmatter_value(page, "api")
        if value is None:
            continue
        method, path = value.split(" ", 1)
        if (method.upper(), path) not in published:
            removed.add(page.relative_to(ROOT).with_suffix("").as_posix())
            page.unlink()
    for directory in sorted(api_root.glob("**/*"), reverse=True):
        if directory.is_dir() and not any(directory.iterdir()):
            directory.rmdir()
    return removed


def _unique_page_path(
    output_dir: Path,
    title: str,
    method: str,
    pair: tuple[str, str],
    api_path: str,
    operation: dict[str, object],
    used_paths: set[Path],
) -> Path:
    base = _slug(title)
    candidates = [base, f"{base}-{method}"]
    operation_id = operation.get("operationId")
    if isinstance(operation_id, str) and operation_id.strip():
        candidates.append(_slug(operation_id))
    expected_api = f"{pair[0]} {api_path}"
    for candidate in candidates:
        page = output_dir / f"{candidate}.mdx"
        if page not in used_paths and (not page.exists() or _frontmatter_value(page, "api") == expected_api):
            return page
    suffix = 2
    while True:
        page = output_dir / f"{base}-{method}-{suffix}.mdx"
        if page not in used_paths and (not page.exists() or _frontmatter_value(page, "api") == expected_api):
            return page
        suffix += 1


def _existing_operations() -> dict[tuple[str, str], Path]:
    result: dict[tuple[str, str], Path] = {}
    for page in sorted(ROOT.glob("api-reference/**/*.mdx")):
        value = _frontmatter_value(page, "api")
        if value is None:
            continue
        method, path = value.split(" ", 1)
        result.setdefault((method.upper(), path), page)
    return result


def _public_title(summary: str) -> str:
    return summary.replace("Mcp", "MCP").replace("Oauth", "OAuth").replace("Subagent", "Sub-agent").replace('"', "'")


def _slug(title: str) -> str:
    value = title.replace("MCP", "mcp").replace("OAuth", "oauth")
    value = re.sub(r"[^a-zA-Z0-9]+", "-", value).strip("-").lower()
    return value


def _description(title: str, path: str, operation: dict[str, object] | None = None) -> str:
    overrides = {
        "/api/v1/agents/{id}/guardrails": "List the guardrail catalog with assignment state for one agent.",
        "/api/v1/artifacts/types": "List lightweight artifact type specs used by runtime clients.",
        "/api/v1/artifact-types": "List or create tenant artifact type definitions.",
        "/api/v1/agent/tools/catalog": "List the tenant-global tool catalog independently of agent assignment.",
        "/api/v1/mention-types/data-objects/catalog": "Inspect provider data objects and field support for mention configuration.",
        "/api/v1/mcp/servers/{server_id}/credentials/self": "List the authenticated user's credential metadata for an MCP server.",
        "/api/v1/integrations/{integration_id}/test": "Test the configured integration with a minimal authenticated provider request.",
        "/api/v1/integrations": "List native integrations with their tenant configuration, credential mode, availability, and provisioning status.",
        "/api/v1/integrations/{integration_id}": "Get or manage one native integration and its tenant configuration.",
        "/api/v1/integrations/{integration_id}/install": "Converge the built-in capabilities of a managed key-pair integration.",
        "/health": "Check whether the API process is running.",
        "/ready": "Check whether the API is ready to serve tenant requests.",
    }
    if path in overrides:
        return overrides[path]
    if operation is not None:
        raw = operation.get("description")
        if isinstance(raw, str) and raw.strip() and not raw.lstrip().startswith("Use this endpoint to"):
            return raw.strip().splitlines()[0]
    return f"{title} in the authenticated tenant API."


def _schema_name(schema: object) -> str | None:
    if not isinstance(schema, dict):
        return None
    ref = schema.get("$ref")
    if isinstance(ref, str):
        return ref.rsplit("/", 1)[-1]
    choices = schema.get("oneOf") or schema.get("anyOf")
    if isinstance(choices, list):
        names = [_schema_name(item) for item in choices]
        names = [name for name in names if name]
        return " or ".join(names) if names else None
    return None


def _request_summary(operation: dict[str, object]) -> str:
    parts: list[str] = []
    parameters = operation.get("parameters")
    if isinstance(parameters, list):
        grouped: dict[str, list[str]] = {}
        for parameter in parameters:
            if not isinstance(parameter, dict):
                continue
            name = parameter.get("name")
            location = parameter.get("in")
            if isinstance(name, str) and isinstance(location, str):
                required = " required" if parameter.get("required") is True else " optional"
                grouped.setdefault(location, []).append(f"`{name}`{required}")
        for location in ("path", "query", "header"):
            names = grouped.get(location, [])
            if names:
                parts.append(f"{location} parameters: {', '.join(names)}")
    request_body = operation.get("requestBody")
    if isinstance(request_body, dict):
        content = request_body.get("content")
        schema_name = None
        if isinstance(content, dict):
            for media_type in content.values():
                if isinstance(media_type, dict):
                    schema_name = _schema_name(media_type.get("schema"))
                    if schema_name:
                        break
        body_label = f"`{schema_name}`" if schema_name else "the documented request body"
        required = " required" if request_body.get("required") is True else " optional"
        parts.append(f"request body: {body_label}{required}")
    return "; ".join(parts) if parts else "no additional parameters"


def _response_summary(operation: dict[str, object]) -> str:
    responses = operation.get("responses")
    if not isinstance(responses, dict):
        return "The endpoint returns the response shown in the API panel."
    success: list[str] = []
    errors: list[str] = []
    for status, response in responses.items():
        if not isinstance(status, str) or not isinstance(response, dict):
            continue
        content = response.get("content")
        schema_name = None
        if isinstance(content, dict):
            for media_type in content.values():
                if isinstance(media_type, dict):
                    schema_name = _schema_name(media_type.get("schema"))
                    if schema_name:
                        break
        label = f"`{status}`" + (f" `{schema_name}`" if schema_name else "")
        (success if status.startswith("2") else errors).append(label)
    result: list[str] = []
    if success:
        result.append(f"Success: {', '.join(success)}.")
    if errors:
        result.append(f"Other documented outcomes: {', '.join(errors)}.")
    return " ".join(result) or "The endpoint returns the response shown in the API panel."


def _mdx_safe_description(value: str) -> str:
    """Keep plain OpenAPI examples from being parsed as JSX expressions."""
    lines: list[str] = []
    in_fence = False
    for line in value.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            lines.append(line)
            continue
        if in_fence:
            lines.append(line)
        else:
            lines.append(line.replace("{", "&#123;").replace("}", "&#125;"))
    return "\n".join(lines)


def _concise_operation_description(value: str) -> str:
    """Keep generated pages focused on endpoint behavior, not Python docstring scaffolding."""
    description = value.strip()
    description = re.split(r"\n(?:Args|Returns|Raises|Shape)::?\s*\n", description, maxsplit=1)[0].strip()
    paragraphs = [part.strip() for part in re.split(r"\n\s*\n", description) if part.strip()]
    return "\n\n".join(paragraphs[:2])


def _body(path: str, method: str, title: str, operation: dict[str, object]) -> str:
    paragraphs: list[str] = []
    operation_description = operation.get("description")
    if (
        isinstance(operation_description, str)
        and operation_description.strip()
        and not operation_description.lstrip().startswith("Use this endpoint to")
    ):
        concise = _concise_operation_description(operation_description)
        paragraphs.append(_mdx_safe_description(concise))
    else:
        paragraphs.append(f"Use this operation when you need to {title[0].lower() + title[1:]}")
    paragraphs.append(f"Request contract: {_request_summary(operation)}.")
    paragraphs.append(_response_summary(operation))
    if path == "/health":
        paragraphs.append("Use this unauthenticated liveness endpoint to confirm that the API process is running.")
    if path == "/ready":
        paragraphs.append("Use this unauthenticated readiness endpoint before sending tenant API traffic.")
    if "/credentials" in path:
        paragraphs.append(
            "Credential values are write-only. Responses contain credential metadata and status, never stored secret values."
        )
    if "/oauth/start" in path:
        paragraphs.append(
            "Open the returned authorization URL in your application and preserve the single-use `state` for the exchange request."
        )
    if "/oauth/exchange" in path:
        paragraphs.append(
            "Submit the provider's authorization `code`, the original single-use `state`, and the same redirect URI used to start the flow."
        )
    if path.endswith("/test") and method == "POST":
        paragraphs.append("This operation performs a live connection test and may consume provider rate limits.")
    if path == "/api/v1/integrations":
        paragraphs.append(
            "Use `credential_mode` to choose the supported lifecycle. Secret field values are never returned."
        )
    if path == "/api/v1/integrations/{integration_id}" and method == "GET":
        paragraphs.append(
            "The response includes required credential-field metadata and redacted configuration state, never plaintext secrets."
        )
    if path == "/api/v1/integrations/{integration_id}" and method == "PUT":
        paragraphs.append(
            "This tenant-admin operation replaces the full credential set and is available only for external API-key integrations."
        )
    if path == "/api/v1/integrations/{integration_id}" and method == "DELETE":
        paragraphs.append(
            "This tenant-admin operation soft-deletes an external API-key override; it does not uninstall native capabilities."
        )
    if path == "/api/v1/integrations/{integration_id}/install":
        paragraphs.append(
            "This tenant-admin operation applies to managed key-pair integrations; other credential modes reject it."
        )
    if path.startswith("/api/v1/mcp/servers/") and path.endswith("/discover"):
        paragraphs.append(
            "Discovery reads the remote catalog, creates newly discovered tools, and provisionally assigns those new tools to MainAgent."
        )
    if path.endswith("/tools/import"):
        paragraphs.append(
            "This explicit recovery path creates one unassigned tenant tool with source `mcp_server`; assign it to an agent separately."
        )
    if path == "/api/v1/mcp/servers/{server_id}" and method == "DELETE":
        paragraphs.append(
            "Deleting a server also removes its imported tool definitions, agent assignments, and stored credentials."
        )
    if "/prompts/config" in path and method in {"PUT", "DELETE"}:
        paragraphs.append(
            "Prompt Builder writes use optimistic revision locks. Read the current configuration before publishing or resetting it."
        )
    if path.endswith("/availability") or path.endswith("/available") or path.endswith("/enabled"):
        paragraphs.append("Availability controls catalog selection; it does not rewrite the underlying definition.")
    if method in {"POST", "PUT", "PATCH", "DELETE"}:
        paragraphs.append(
            "This is a state-changing operation; validate the target tenant and identifier before retrying."
        )
    if isinstance(operation.get("responses"), dict) and "202" in operation["responses"]:
        paragraphs.append(
            "The operation is asynchronous; persist the returned job or operation identifier and poll its status before assuming completion."
        )
    return "\n\n".join(paragraphs)


def main() -> None:
    spec = public_spec(json.loads(SPEC_PATH.read_text()))
    published = {
        (method.upper(), path)
        for path, path_item in spec["paths"].items()
        for method in HTTP_METHODS
        if isinstance(path_item.get(method), dict)
    }
    removed_pages = _prune_stale_operations(published)
    existing = _existing_operations()
    generated: dict[str, list[str]] = {group.key: [] for group in GROUPS}
    generated_page_set: set[str] = set()
    used_paths: set[Path] = set()
    documented_pairs = set(existing)
    added_count = 0

    for group in GROUPS:
        output_dir = ROOT / "api-reference" / group.key
        for api_path, path_item in spec["paths"].items():
            if not any(api_path.startswith(prefix) for prefix in group.prefixes):
                continue
            for method in HTTP_METHODS:
                operation = path_item.get(method)
                if operation is None:
                    continue
                pair = (method.upper(), api_path)
                title = _public_title(operation.get("summary") or operation["operationId"])
                existing_page = existing.get(pair)
                if existing_page is not None:
                    if group.key == "tools" and existing_page.name in {
                        "execute-tool.mdx",
                        "list-tools.mdx",
                        "register-tool.mdx",
                        "remove-tool.mdx",
                        "update-tool.mdx",
                    }:
                        continue
                    page = existing_page
                else:
                    output_dir.mkdir(parents=True, exist_ok=True)
                    page = _unique_page_path(output_dir, title, method, pair, api_path, operation, used_paths)
                used_paths.add(page)
                description = _description(title, api_path, operation).replace('"', "'")
                content = (
                    "---\n"
                    f'title: "{title}"\n'
                    f'description: "{description}"\n'
                    f"api: {pair[0]} {api_path}\n"
                    "---\n\n"
                    f"{_body(api_path, pair[0], title, operation)}\n"
                )
                # Existing pages may contain curated examples and workflow guidance.
                # The OpenAPI panel is refreshed from ``openapi.json``; preserve the
                # hand-authored body and only materialize pages for new operations.
                if existing_page is None:
                    page.write_text(content)
                    added_count += 1
                rel = page.relative_to(ROOT).with_suffix("").as_posix()
                generated[group.key].append(rel)
                generated_page_set.add(rel)
                documented_pairs.add(pair)

    additional: dict[str, list[str]] = {}
    resources_root = ROOT / "api-reference" / "resources"
    for api_path, path_item in spec["paths"].items():
        for method in HTTP_METHODS:
            operation = path_item.get(method)
            if operation is None:
                continue
            pair = (method.upper(), api_path)
            existing_page = existing.get(pair)
            if pair in documented_pairs and not (existing_page is not None and resources_root in existing_page.parents):
                continue
            if (
                existing_page is not None
                and existing_page.relative_to(ROOT).with_suffix("").as_posix() in generated_page_set
            ):
                continue
            raw_tag = (operation.get("tags") or ["Other"])[0]
            target = TAG_TARGETS.get(raw_tag, _public_title(raw_tag.replace("-", " ").title()))
            title = _public_title(operation.get("summary") or operation["operationId"])
            output_dir = resources_root / _slug(target)
            if existing_page is not None:
                page = existing_page
            else:
                output_dir.mkdir(parents=True, exist_ok=True)
                page = _unique_page_path(output_dir, title, method, pair, api_path, operation, used_paths)
            used_paths.add(page)
            description = _description(title, api_path, operation).replace('"', "'")
            if existing_page is None:
                page.write_text(
                    "---\n"
                    f'title: "{title}"\n'
                    f'description: "{description}"\n'
                    f"api: {pair[0]} {api_path}\n"
                    "---\n\n"
                    f"{_body(api_path, pair[0], title, operation)}\n"
                )
                added_count += 1
            additional.setdefault(target, []).append(page.relative_to(ROOT).with_suffix("").as_posix())
            documented_pairs.add(pair)

    docs_path = ROOT / "docs.json"
    docs = json.loads(docs_path.read_text())
    tabs = {tab["tab"]: tab for tab in docs["navigation"]["tabs"]}

    api_groups = tabs["API Reference"]["groups"]
    existing_api_groups = {
        group["group"]: {
            **group,
            "pages": [page for page in group["pages"] if page not in removed_pages and page not in generated_page_set],
        }
        for group in api_groups
    }
    tools_pages = existing_api_groups.get("Tools", {"group": "Tools", "pages": []})["pages"]
    existing_api_groups["Tools"] = {"group": "Tools", "pages": tools_pages + generated["tools"]}
    new_api_groups = {
        "Guardrails": {"group": "Guardrails", "pages": generated["guardrails"]},
        "Prompt Builder": {"group": "Prompt Builder", "pages": generated["prompt-builder"]},
        "Toolkits": {"group": "Toolkits", "pages": generated["toolkits"]},
        "MCP Servers": {"group": "MCP Servers", "pages": generated["mcp"]},
        "Integrations": {"group": "Integrations", "pages": generated["integrations"]},
        "Mentions": {"group": "Mentions", "pages": generated["mentions"]},
        "Artifacts": {"group": "Artifacts", "pages": generated["artifacts"]},
    }
    merged_groups = {**existing_api_groups, **new_api_groups}
    for name, pages in additional.items():
        if name in merged_groups:
            current_pages = merged_groups[name]["pages"]
            merged_groups[name]["pages"] = current_pages + [page for page in pages if page not in current_pages]
        else:
            merged_groups[name] = {"group": name, "pages": pages}
    merged_groups = {name: group for name, group in merged_groups.items() if group["pages"]}
    tabs["API Reference"]["groups"] = [merged_groups[name] for name in FULL_API_ORDER if name in merged_groups]
    tabs["API Reference"]["groups"].extend(
        merged_groups[name] for name in sorted(merged_groups) if name not in FULL_API_ORDER
    )

    docs_path.write_text(json.dumps(docs, indent=2) + "\n")
    total = sum(len(pages) for pages in generated.values())
    additional_total = sum(len(pages) for pages in additional.values())
    print(
        f"removed {len(removed_pages)} stale, added {added_count} new, preserved {len(existing)} existing operation pages"
    )
    print(f"generated {total} curated and {additional_total} additional operation pages")
    for group, pages in generated.items():
        print(f"{group}: {len(pages)}")
    print(f"total documented operations: {len(documented_pairs)}")


if __name__ == "__main__":
    main()
