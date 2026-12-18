#!/usr/bin/env python3
"""Audit root SDK namespace and resource-method parity against the docs index.

The audit intentionally compares source trees rather than installed packages.
Update the documented alias and method allowlists when a public SDK surface is
deliberately different; an unlisted difference is a validation failure.
"""

from __future__ import annotations

import argparse
import ast
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
INDEX = ROOT / "sdk" / "resource-index.mdx"

ROOT_ALIASES = {
    "cache": "cached_results",
}

ROOT_NAMESPACE_ALLOWLIST = {
    "python": set(),
    "typescript": {"slack_admin"},
}

# These surfaces belong to deployment extensions. They may remain in a
# composed SDK source tree for compatibility, but are intentionally absent
# from the AgentFlow core docs.
DOCS_EXCLUDED_ROOT_NAMESPACES = {"tasks"}
DOCS_EXCLUDED_METHODS = {
    "artifacts": {
        "python": {
            "schedule_meeting",
            "create_task",
            "update_automation",
            "automation",
            "launch_automation",
            "pause_automation",
            "resume_automation",
            "run_automation_now",
            "delete_automation",
        },
        "typescript": {
            "schedule_meeting",
            "create_task",
            "update_automation",
            "automation",
            "launch_automation",
            "pause_automation",
            "resume_automation",
            "run_automation_now",
            "delete_automation",
            "upsert_scheduled_task",
            "set_scheduled_task_active",
            "delete_scheduled_task",
            "create_agent_automation",
            "set_agent_automation_active",
            "delete_agent_automation",
        },
    },
}

SURFACE_ALIASES = {"slack_admin": "slack"}

# These are public OpenAPI surfaces with no root resource in either SDK. The
# values are representative published paths and are also required in the docs
# index so the distinction remains visible to users.
REST_ONLY_NAMESPACES = {
    "files": "/api/v1/files",
    "product_metadata": "/api/v1/features",
    "mcp_catalog": "/api/v1/mcp/catalog",
}

# Intentional method differences in the current public SDK source trees. Every
# non-excluded entry is documented in sdk/resource-index.mdx; an unlisted
# difference fails.
METHOD_ALLOWLIST = {
    "agents": {
        "python": {"stream_raw"},
        "typescript": {"list_display_names", "mention_manifest", "set_display_name"},
    },
    "agents.subagents": {"python": set(), "typescript": {"set_enabled"}},
    "agents.tools": {"python": set(), "typescript": {"set_enabled"}},
    "artifacts": {
        "python": set(),
        "typescript": {
            "regenerate_podcast_audio",
            "set_type_availability",
        },
    },
    "batches": {"python": set(), "typescript": {"run"}},
    "cancellations": {"python": set(), "typescript": {"cancel_root_call", "cancel_task"}},
    "completions": {"python": set(), "typescript": {"label"}},
    "conversations": {"python": set(), "typescript": {"recover", "retrieve", "watch_frames"}},
    "mcp_servers": {"python": {"retrieve"}, "typescript": set()},
    "memory": {"python": {"get", "retrieve"}, "typescript": set()},
    "models": {"python": set(), "typescript": {"admin_configurations", "admin_model_options"}},
    "skills": {
        "python": set(),
        "typescript": {"set_agent_registration", "set_availability", "set_enabled"},
    },
    "slack": {
        "python": set(),
        "typescript": {
            "health",
            "list_installations",
            "list_user_links",
            "oauth_exchange",
            "oauth_install_url",
            "retrieve_installation",
            "revoke_installation",
            "save_installation",
            "save_settings",
            "set_installation_status",
            "settings",
            "test_installation",
            "upsert_user_link",
        },
    },
    "toolkits": {"python": {"export", "uninstall"}, "typescript": set()},
    "wiki": {"python": {"pages"}, "typescript": set()},
}

CLASS_SURFACES = {
    "AgentTools": "agents.tools",
    "AgentSubagents": "agents.subagents",
    "AgentPrompts": "agents.prompts",
    "AgentKnowledgeBases": "agents.knowledge_bases",
    "AgentCapabilities": "agents.capabilities",
    "Agents": "agents",
    "Llm": "llm",
    "McpCatalog": "mcp_catalog",
    "McpServers": "mcp_servers",
    "MentionTypes": "mention_types",
    "TenantSettings": "settings",
}


def _camel_to_snake(value: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", value).lower()


def _surface_for_class(class_name: str) -> str:
    suffix = class_name.removeprefix("Async").removesuffix("Resource")
    return CLASS_SURFACES.get(suffix, _camel_to_snake(suffix))


def _canonical_surface(surface: str) -> str:
    return SURFACE_ALIASES.get(surface, surface)


def _python_source(repository: Path, relative: str) -> str:
    path = repository / "src" / "agentflow" / relative
    if not path.is_file():
        raise SystemExit(f"Python SDK source file not found: {path}")
    return path.read_text()


def _python_root_namespaces(repository: Path) -> set[str]:
    module = ast.parse(_python_source(repository, "_client.py"))
    client = next(item for item in module.body if isinstance(item, ast.ClassDef) and item.name == "AsyncAgentFlow")
    return {
        item.target.id for item in client.body if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name)
    }


def _python_methods(repository: Path) -> dict[str, set[str]]:
    result: dict[str, set[str]] = {}
    directory = repository / "src" / "agentflow" / "resources"
    for path in sorted(directory.glob("*.py")):
        module = ast.parse(path.read_text())
        for item in module.body:
            if not isinstance(item, ast.ClassDef) or not item.name.startswith("Async"):
                continue
            if item.name == "AsyncResource":
                continue
            surface = _canonical_surface(_surface_for_class(item.name))
            result[surface] = {
                method.name
                for method in item.body
                if isinstance(method, (ast.AsyncFunctionDef, ast.FunctionDef)) and not method.name.startswith("_")
            }
    return result


def _typescript_source(repository: Path, relative: str) -> str:
    path = repository / "src" / relative
    if not path.is_file():
        raise SystemExit(f"TypeScript SDK source file not found: {path}")
    return path.read_text()


def _typescript_root_namespaces(repository: Path) -> set[str]:
    source = _typescript_source(repository, "client.ts")
    return set(re.findall(r"(?m)^\s{2}([a-z_][a-z0-9_]*)!:\s+Async[A-Za-z0-9]+Resource;", source))


def _typescript_methods(repository: Path) -> dict[str, set[str]]:
    result: dict[str, set[str]] = {}
    for path in sorted((repository / "src" / "resources").glob("*.ts")):
        source = path.read_text()
        classes = list(re.finditer(r"export class (Async\w+Resource)\s+extends\s+AsyncResource\s*\{", source))
        for index, match in enumerate(classes):
            surface = _canonical_surface(_surface_for_class(match.group(1)))
            next_class = classes[index + 1].start() if index + 1 < len(classes) else len(source)
            body = source[match.end() : next_class]
            result[surface] = {
                method.group(2)
                for method in re.finditer(
                    r"(?m)^\s*(?:(private|protected|public)\s+)?(?:static\s+)?async\s+\*?\s*([A-Za-z_$][\w$]*)(?:<[^>\n]+>)?\s*\(",
                    body,
                )
                if method.group(1) not in {"private", "protected"}
            }
    return result


def _canonical_namespaces(namespaces: set[str]) -> set[str]:
    return {ROOT_ALIASES.get(namespace, namespace) for namespace in namespaces}


def _require_documented_index(index: str, python: set[str], typescript: set[str]) -> None:
    for namespace in sorted(python | typescript):
        if namespace in DOCS_EXCLUDED_ROOT_NAMESPACES:
            continue
        if f"client.{namespace}" not in index:
            raise SystemExit(f"SDK namespace is not documented in resource-index.mdx: {namespace}")
    for alias, canonical in ROOT_ALIASES.items():
        if f"client.{alias}" not in index or f"client.{canonical}" not in index:
            raise SystemExit(f"SDK alias is not documented: client.{alias} -> client.{canonical}")
    for language, namespaces in ROOT_NAMESPACE_ALLOWLIST.items():
        for namespace in namespaces:
            if f"client.{namespace}" not in index:
                raise SystemExit(f"{language}-only SDK namespace is not documented: client.{namespace}")
    if "Both current SDK clients mount" not in index:
        raise SystemExit("resource-index.mdx is missing shared root namespace documentation")
    if "## Documented SDK aliases" not in index:
        raise SystemExit("resource-index.mdx is missing the documented SDK alias allowlist")
    if "## Backend REST surfaces without a root SDK namespace" not in index:
        raise SystemExit("resource-index.mdx is missing the REST-only SDK allowlist")
    for name, path in REST_ONLY_NAMESPACES.items():
        if path not in index:
            raise SystemExit(f"REST-only namespace is not documented with its path: {name} ({path})")
    if "## Cross-SDK method allowlist" not in index:
        raise SystemExit("resource-index.mdx is missing the cross-SDK method allowlist")
    for surface, methods in METHOD_ALLOWLIST.items():
        for language in ("python", "typescript"):
            for method in sorted(methods[language]):
                if f"`{method}`" not in index:
                    raise SystemExit(f"allowlisted {language}-only method is not documented: {surface}.{method}")
    for surface, methods in DOCS_EXCLUDED_METHODS.items():
        for language, excluded in methods.items():
            for method in sorted(excluded):
                if f"`{method}`" in index:
                    raise SystemExit(
                        f"extension-only {language} method is documented in core index: {surface}.{method}"
                    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--python-sdk",
        type=Path,
        default=ROOT.parent / "agentflow-python-sdk",
    )
    parser.add_argument(
        "--typescript-sdk",
        type=Path,
        default=ROOT.parent / "agentflow-typescript-sdk",
    )
    args = parser.parse_args()

    python_root = _python_root_namespaces(args.python_sdk)
    typescript_root = _typescript_root_namespaces(args.typescript_sdk)
    python_canonical = _canonical_namespaces(python_root)
    typescript_canonical = _canonical_namespaces(typescript_root)
    unexpected_python = python_canonical - typescript_canonical - ROOT_NAMESPACE_ALLOWLIST["python"]
    unexpected_typescript = typescript_canonical - python_canonical - ROOT_NAMESPACE_ALLOWLIST["typescript"]
    unexpected_python -= DOCS_EXCLUDED_ROOT_NAMESPACES
    unexpected_typescript -= DOCS_EXCLUDED_ROOT_NAMESPACES
    if unexpected_python or unexpected_typescript:
        raise SystemExit(
            "SDK root namespace mismatch:\n"
            f"  Python-only: {sorted(unexpected_python)}\n"
            f"  TypeScript-only: {sorted(unexpected_typescript)}"
        )

    python_methods = _python_methods(args.python_sdk)
    typescript_methods = _typescript_methods(args.typescript_sdk)
    surfaces = set(python_methods) | set(typescript_methods)
    mounted = _canonical_namespaces(python_root) | _canonical_namespaces(typescript_root)
    mounted.update(SURFACE_ALIASES.values())
    for surface in sorted(surfaces):
        if surface in DOCS_EXCLUDED_ROOT_NAMESPACES:
            continue
        if not any(surface == namespace or surface.startswith(f"{namespace}.") for namespace in mounted):
            continue
        python_only = python_methods.get(surface, set()) - typescript_methods.get(surface, set())
        typescript_only = typescript_methods.get(surface, set()) - python_methods.get(surface, set())
        allowed = METHOD_ALLOWLIST.get(surface, {"python": set(), "typescript": set()})
        excluded = DOCS_EXCLUDED_METHODS.get(surface, {"python": set(), "typescript": set()})
        python_only -= excluded["python"]
        typescript_only -= excluded["typescript"]
        if python_only != allowed["python"] or typescript_only != allowed["typescript"]:
            raise SystemExit(
                f"SDK method mismatch in {surface}:\n"
                f"  Python-only: {sorted(python_only)} (allowlist: {sorted(allowed['python'])})\n"
                f"  TypeScript-only: {sorted(typescript_only)} (allowlist: {sorted(allowed['typescript'])})"
            )

    index = INDEX.read_text()
    _require_documented_index(index, python_root, typescript_root)
    print(
        "SDK namespace/method parity audit passed: "
        f"{len(python_root)} Python root namespaces, {len(typescript_root)} TypeScript root namespaces, "
        f"{len(surfaces)} resource surfaces, {len(ROOT_ALIASES)} documented aliases, "
        f"{len(REST_ONLY_NAMESPACES)} documented REST-only namespaces"
    )


if __name__ == "__main__":
    main()
