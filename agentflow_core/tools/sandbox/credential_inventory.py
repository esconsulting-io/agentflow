"""Metadata-only saved sandbox source inventory and exact-source owner review."""

from collections.abc import Awaitable, Callable, Mapping, Sequence
import hashlib
import json
import re
from typing import Any

from agentflow_core.observability.enhanced_logger import get_logger

logger = get_logger()

ModuleLoader = Callable[[dict[str, Any]], Awaitable[str]]
_RAW_ACCESS = re.compile(r"integration\s*\.\s*credential\b|[.\[]\s*['\"]?credential\b|integration\.credential")
_HOST_ACCESS = re.compile(r"hostCall|callHost|__agentflow_sandbox_host_rpc_sender__")
_DYNAMIC_CODE = re.compile(r"\beval\s*\(|\bFunction\s*\(|\bReflect\s*[.\[]")
TOOL_INVENTORY_QUERY = """
SELECT t.id::text AS tool_id, t.source, t.available, t.archived_at, t.function_code,
       t.configuration, t.extra_metadata,
       COALESCE(a.active_assignments, 0) AS active_assignments
FROM tools t
LEFT JOIN (SELECT tool_id, count(*) AS active_assignments FROM agent_tools WHERE archived_at IS NULL GROUP BY tool_id) a
  ON a.tool_id = t.id
WHERE t.source IN ('custom', 'toolkit')
   OR (t.function_code IS NOT NULL AND t.function_code <> '')
   OR t.extra_metadata ? 'module_s3_key'
ORDER BY t.id
"""


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _source_summary(source: str) -> dict[str, Any]:
    return {
        "source_sha256": _digest(source),
        "source_bytes": len(source.encode()),
        "raw_credential_reference": _RAW_ACCESS.search(source) is not None,
        "host_rpc_reference": _HOST_ACCESS.search(source) is not None,
        "dynamic_code_reference": _DYNAMIC_CODE.search(source) is not None,
        "host_client_reference": re.search(r"\.\s*client\s*\(", source) is not None,
    }


async def inventory_rows(
    rows: Sequence[Mapping[str, Any]], *, tenant: str, module_loader: ModuleLoader | None = None
) -> dict[str, Any]:
    """Inspect stored inline and archived-module code without returning code, config values or object keys.

    Modules are loaded at most once per digest, including failures. Missing blobs and malformed metadata block
    retirement; a static scan alone never certifies dynamically executable JavaScript as safe.
    """
    tools = []
    modules: dict[str, dict[str, Any]] = {}
    for row in rows:
        configuration, metadata = row["configuration"], row["extra_metadata"]
        lifecycle_known = row.get("lifecycle_known", True)
        item = {
            "tool_id": row["tool_id"],
            "kind": row["source"],
            "available": row["available"] if lifecycle_known else None,
            "archived": row["archived_at"] is not None if lifecycle_known else None,
            "active_assignments": row["active_assignments"],
        }
        if not isinstance(configuration, dict) or not isinstance(metadata, dict):
            tools.append({**item, "source_status": "invalid_metadata"})
            continue
        item["execution_contract_sha256"] = _digest(
            json.dumps({"configuration": configuration, "metadata": metadata}, sort_keys=True, separators=(",", ":"))
        )
        if "custom_api" in configuration:
            tools.append({**item, "source_status": "host_managed_api"})
            continue
        inline = row["function_code"]
        module_hash = metadata.get("module_sha256")
        if row["source"] == "toolkit" or module_hash is not None:
            if not isinstance(module_hash, str) or re.fullmatch(r"[0-9a-f]{64}", module_hash) is None:
                tools.append({**item, "source_status": "invalid_module_identity"})
                continue
            if module_hash not in modules:
                if module_loader is None:
                    modules[module_hash] = {"source_status": "module_not_read"}
                else:
                    try:
                        source = await module_loader(metadata)
                        if _digest(source) != module_hash:
                            modules[module_hash] = {"source_status": "module_integrity_mismatch"}
                        else:
                            modules[module_hash] = {"source_status": "inspected", **_source_summary(source)}
                    except Exception as exc:  # noqa: BLE001 - do not expose storage errors, paths or source snippets
                        logger.warning(
                            "Sandbox module source could not be read",
                            event="sandbox.inventory.module_unreadable",
                            exc_info=True,
                        )
                        modules[module_hash] = {"source_status": "module_unreadable", "error_type": type(exc).__name__}
            tools.append({**item, "module_sha256": module_hash, **modules[module_hash]})
        elif isinstance(inline, str) and inline:
            tools.append({**item, "source_status": "inspected", **_source_summary(inline)})
        else:
            tools.append({**item, "source_status": "source_unavailable"})
    tools.sort(key=lambda tool: tool["tool_id"])
    snapshot = json.dumps({"tenant": tenant, "tools": tools}, sort_keys=True, separators=(",", ":"))
    return {
        "version": 1,
        "inventory_sha256": _digest(snapshot),
        "tools": tools,
        "source_complete": all(tool["source_status"] in {"inspected", "host_managed_api"} for tool in tools),
        "review_required": True,
    }


def reviewed_inventory(inventory: dict[str, Any], manifest: Any) -> dict[str, Any]:
    """Check an operator's exact-source review; never echo free-text review evidence or reviewer identities."""
    refused = {"review_complete": False, "retirement_eligible_for_requested_tenant": False}
    if not isinstance(manifest, dict) or set(manifest) != {
        "version",
        "inventory_sha256",
        "reviewed_by",
        "change_id",
        "tools",
    }:
        return {**refused, "review_error": "invalid_manifest"}
    if (
        type(manifest["version"]) is not int
        or manifest["version"] != 1
        or manifest["inventory_sha256"] != inventory["inventory_sha256"]
        or not isinstance(manifest["reviewed_by"], str)
        or not manifest["reviewed_by"]
        or not isinstance(manifest["change_id"], str)
        or not manifest["change_id"]
        or not isinstance(manifest["tools"], list)
    ):
        return {**refused, "review_error": "stale_or_invalid_review"}
    by_id = {}
    for entry in manifest["tools"]:
        if (
            not isinstance(entry, dict)
            or set(entry) != {"tool_id", "source_sha256", "decision", "evidence"}
            or not isinstance(entry["tool_id"], str)
            or entry["tool_id"] in by_id
            or not isinstance(entry["decision"], str)
            or entry["decision"] not in {"migrated_to_host_client", "no_raw_access", "retired"}
            or not isinstance(entry["evidence"], str)
            or not entry["evidence"]
        ):
            return {**refused, "review_error": "invalid_tool_review"}
        by_id[entry["tool_id"]] = entry
    required = {tool["tool_id"] for tool in inventory["tools"] if tool["source_status"] != "host_managed_api"}
    if not inventory["source_complete"] or set(by_id) != required:
        return {**refused, "review_error": "incomplete_source_or_review"}
    for tool in inventory["tools"]:
        if tool["source_status"] == "host_managed_api":
            continue
        review = by_id[tool["tool_id"]]
        if review["source_sha256"] != tool.get("source_sha256"):
            return {**refused, "review_error": "source_changed"}
        if review["decision"] == "retired":
            if tool["available"] or not tool["archived"] or tool["active_assignments"]:
                return {**refused, "review_error": "tool_not_retired"}
        elif review["decision"] == "migrated_to_host_client" and (
            not tool["host_client_reference"]
            or tool["raw_credential_reference"]
            or tool["host_rpc_reference"]
            or tool["dynamic_code_reference"]
        ):
            return {**refused, "review_error": "migration_requires_review"}
    return {
        "review_complete": True,
        "retirement_eligible_for_requested_tenant": True,
        "review_manifest_sha256": _digest(json.dumps(manifest, sort_keys=True, separators=(",", ":"))),
    }
