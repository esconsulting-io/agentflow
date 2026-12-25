"""Env-flag registry and generated configuration reference (rulebook CFG-1, CFG-4; roadmap C28)."""

from __future__ import annotations

import ast
import json
from pathlib import Path
import tomllib

from packaging.version import Version

from agentflow_core.config.flag_registry import FLAGS
from agentflow_core.config.settings import Settings
from scripts import gen_settings_docs

_ROOT = Path(__file__).parents[3]
_BASELINE = json.loads((_ROOT / "verification" / "settings_contract_baseline.json").read_text(encoding="utf-8"))


def _env_bool_keys() -> set[str]:
    keys = set()
    for rel in gen_settings_docs.SCANNED:
        for node in ast.walk(ast.parse((_ROOT / rel).read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "_env_bool"
                and isinstance(node.args[0], ast.Constant)
            ):
                keys.add(node.args[0].value)
    return keys


def _boolean_flags() -> set[str]:
    return {name for name, field in Settings.model_fields.items() if field.annotation is bool} | _env_bool_keys()


def test_every_boolean_flag_is_registered() -> None:
    missing = sorted(_boolean_flags() - set(FLAGS))
    assert not missing, (
        f"Register these flags in agentflow_core/config/flag_registry.py with a kind (and "
        f"remove_by if rollout): {missing}"
    )
    unknown = sorted(set(FLAGS) - _boolean_flags())
    assert not unknown, f"agentflow_core/config/flag_registry.py lists flags nothing reads; remove them: {unknown}"


def test_rollout_flags_are_removed_by_their_release() -> None:
    version = Version(tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"])
    overdue = sorted(
        f"{name} (remove by {flag.remove_by})"
        for name, flag in FLAGS.items()
        if flag.remove_by is not None and Version(flag.remove_by) <= version
    )
    assert not overdue, (
        f"Rollout flags past their remove-by release {version}: delete the flag and keep the end-state behaviour, "
        f"or move remove_by with a reason: {overdue}"
    )


def test_configuration_reference_is_generated_from_config() -> None:
    expected = gen_settings_docs.render()
    assert gen_settings_docs.OUTPUT.read_text(encoding="utf-8") == expected, (
        "docs/configuration-reference.md is stale; run `python scripts/gen_settings_docs.py`"
    )


def test_new_env_reads_are_documented() -> None:
    undocumented = {
        entry.name
        for entry in gen_settings_docs.module_env_reads()
        if not entry.description and entry.name not in FLAGS
    }
    baseline = set(_BASELINE["undocumented_env_reads"])
    new = sorted(undocumented - baseline)
    assert not new, f"Put a comment above each new environment read in config/ (it becomes its docs): {new}"
    stale = sorted(baseline - undocumented)
    assert not stale, f"Remove documented or deleted names from undocumented_env_reads in the baseline: {stale}"
