from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MANIFEST_PATH = Path("uploads/knowledge_bases/manifest.json")


def _ensure_manifest_parent() -> None:
    MANIFEST_PATH.parent.mkdir(parents=True, exist_ok=True)


def load_kb_manifest() -> dict[str, Any]:
    try:
        if MANIFEST_PATH.exists():
            data = json.loads(MANIFEST_PATH.read_text())
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}
    return {}


def save_kb_manifest(manifest: dict[str, Any]) -> None:
    _ensure_manifest_parent()
    MANIFEST_PATH.write_text(json.dumps(manifest, indent=2))


def to_relative(path: str) -> str:
    try:
        p = Path(path)
        return str(p)
    except Exception:
        return path


def save_kb_manifest_entry(name: str, kb_info: dict[str, Any]) -> None:
    manifest = load_kb_manifest()
    now = datetime.now(timezone.utc).isoformat()
    entry = manifest.get(name) or {}
    entry.update(
        {
            "name": name,
            "description": kb_info.get("description"),
            "group": kb_info.get("group", "Knowledge Bases"),
            "tags": kb_info.get("tags", []),
            "vector_db_type": kb_info.get("vector_db_type", "faiss"),
            "search_type": kb_info.get("search_type", "semantic"),
            "chunk_size": kb_info.get("chunk_size", 500),
            "chunk_overlap": kb_info.get("chunk_overlap", 50),
            "files": [to_relative(p) for p in kb_info.get("files", [])],
            "created_at": entry.get("created_at") or now,
            "updated_at": now,
        }
    )
    manifest[name] = entry
    save_kb_manifest(manifest)


def remove_kb_manifest_entry(name: str) -> None:
    manifest = load_kb_manifest()
    if name in manifest:
        del manifest[name]
        save_kb_manifest(manifest)
