"""Read the canonical SPA-generated boundary index without geographic identity inference."""

from functools import lru_cache
from hashlib import sha256
import json
from typing import Any

from agentflow_core.core_paths import BUNDLED_ROOT

_REFERENCE_ROOT = BUNDLED_ROOT / "skills" / "map-geography" / "references"
RegionKey = tuple[str, str, str]


def region_key(entry: dict[str, Any]) -> RegionKey:
    return entry["dataset_id"], entry["version"], entry["id"]


def parent_key(entry: dict[str, Any]) -> RegionKey | None:
    parent_id = entry.get("parent_id")
    if parent_id is None:
        if "parent_dataset_id" in entry or "parent_version" in entry:
            raise ValueError("Bundled root regions cannot contain parent dataset/version metadata")
        return None
    parent_dataset_id = entry.get("parent_dataset_id")
    parent_version = entry.get("parent_version")
    if (
        not isinstance(parent_dataset_id, str)
        or not parent_dataset_id
        or not isinstance(parent_version, str)
        or not parent_version
        or not isinstance(parent_id, str)
        or not parent_id
    ):
        raise ValueError("Bundled map geography requires complete explicit parent identities")
    return parent_dataset_id, parent_version, parent_id


@lru_cache(maxsize=1)
def _manifest() -> dict[str, Any]:
    return json.loads((_REFERENCE_ROOT / "manifest.json").read_text())


@lru_cache(maxsize=1)
def _registry() -> tuple[set[tuple[str, str]], dict[RegionKey, dict[str, Any]]]:
    manifest = _manifest()
    if manifest["schema_version"] != 1 or manifest["region_index"] != "region-index.json":
        raise ValueError("Unsupported bundled map geography manifest")
    definitions = {(entry["id"], entry["version"]): entry for entry in manifest["datasets"]}
    datasets = set(definitions)
    records = {}
    for entry in json.loads((_REFERENCE_ROOT / "region-index.json").read_text()):
        required = {"dataset_id", "version", "level", "id"}
        if not required <= entry.keys() or any(
            not isinstance(entry[key], str) or not entry[key] for key in ("dataset_id", "version", "level", "id")
        ):
            raise ValueError("Bundled map geography requires exact identity, level and parent fields")
        key = region_key(entry)
        definition = definitions.get(key[:2])
        if definition is not None and "geometry_file" not in definition and "parent_id" not in entry:
            raise ValueError("Expanded bundled regions require an explicit parent or null root")
        if (
            definition is not None
            and "geometry_file" not in definition
            and (not isinstance(entry.get("geometry_path"), str) or not entry["geometry_path"])
        ):
            raise ValueError("Expanded bundled regions require an explicit generated geometry path")
        if key[:2] not in datasets or key in records:
            raise ValueError("Bundled map geography index has an invalid or duplicate identity")
        records[key] = entry
    for entry in records.values():
        parent = parent_key(entry)
        if parent is not None and parent not in records:
            raise ValueError("Bundled map geography index refers to an absent parent")
    return datasets, records


def region(dataset_id: str, version: str, region_id: str) -> dict[str, Any]:
    datasets, records = _registry()
    if (dataset_id, version) not in datasets:
        raise ValueError("Unknown map boundary dataset or version; consult map-geography")
    entry = records.get((dataset_id, version, region_id))
    if entry is None:
        raise ValueError("Unknown region ID for the selected boundary dataset/version")
    return entry


def validate_boundary(dataset_id: str, version: str, level: str) -> None:
    if (dataset_id, version) not in _registry()[0]:
        raise ValueError("Unknown map boundary dataset or version; consult map-geography")
    manifest = _manifest()
    entry = next(item for item in manifest["datasets"] if (item["id"], item["version"]) == (dataset_id, version))
    if level not in entry["levels"]:
        raise ValueError("Boundary level is unavailable in the selected dataset/version")


def is_ancestor(ancestor: RegionKey, entry: dict[str, Any]) -> bool:
    """Follow exact generated cross-dataset/version parent references."""
    records = _registry()[1]
    seen = set()
    while (parent := parent_key(entry)) is not None:
        if parent == ancestor:
            return True
        if parent in seen:
            raise ValueError("Bundled map geography index contains a parent cycle")
        seen.add(parent)
        entry = records[parent]
    return False


@lru_cache(maxsize=1)
def _reference_hashes() -> tuple[str, str]:
    return (
        sha256((_REFERENCE_ROOT / "region-index.json").read_bytes()).hexdigest(),
        sha256((_REFERENCE_ROOT / "geometry-assets.json").read_bytes()).hexdigest(),
    )


def geography_snapshot(boundaries: list[tuple[str, str]]) -> dict[str, Any]:
    """Bind prepared maps to exact bundled geometry metadata, never authored hashes."""
    index_hash, assets_hash = _reference_hashes()
    return {
        "region_index_sha256": index_hash,
        "geometry_assets_sha256": assets_hash,
        "datasets": [{"dataset_id": dataset, "version": version} for dataset, version in sorted(set(boundaries))],
    }


def boundary_regions(dataset_id: str, version: str, level: str, parent: RegionKey | None) -> dict[str, dict[str, Any]]:
    """Declared extent includes missing-data regions; row presence never determines geography."""
    validate_boundary(dataset_id, version, level)
    if parent is not None:
        region(*parent)
    return {
        entry["id"]: entry
        for key, entry in _registry()[1].items()
        if key[:2] == (dataset_id, version)
        and entry["level"] == level
        and (parent is None or is_ancestor(parent, entry))
    }
