"""Materialize Deno sandbox bundles with the tenant SDK import map."""

from __future__ import annotations

import json
import os
import shutil

_SDK_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "..", "sandbox", "agentflow-sandbox", "sdk")
)


def materialize_sandbox_bundle(*, bundle_dir: str, source: str, module_basename: str = "module.ts") -> None:
    """Write tenant module source and the ``@agentflow/sandbox`` SDK into ``bundle_dir``."""
    module_path = os.path.join(bundle_dir, module_basename)
    with open(module_path, "w", encoding="utf-8") as handle:
        handle.write(source)

    sdk_target = os.path.join(bundle_dir, "agentflow_sandbox")
    if os.path.isdir(sdk_target):
        shutil.rmtree(sdk_target)
    shutil.copytree(_SDK_DIR, sdk_target)

    deno_config = {
        "imports": {
            "@agentflow/sandbox": "./agentflow_sandbox/mod.ts",
        }
    }
    with open(os.path.join(bundle_dir, "deno.json"), "w", encoding="utf-8") as handle:
        json.dump(deno_config, handle, indent=2)
        handle.write("\n")


def sandbox_bundle_config_path(bundle_dir: str) -> str | None:
    config_path = os.path.join(bundle_dir, "deno.json")
    return config_path if os.path.isfile(config_path) else None


__all__ = ["materialize_sandbox_bundle", "sandbox_bundle_config_path"]
