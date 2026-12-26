"""Run an installed or local extension's startup checks in a fresh Python process.

The child executes trusted extension code. Process isolation resets Core registries,
but does not sandbox the code or restrict access to the filesystem or network.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import math
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from typing import get_args

from pydantic import JsonValue, TypeAdapter, ValidationError

from agentflow_core.config import environment as envvars
from agentflow_core.extension_settings import SettingsSection
from agentflow_core.plugins.registry import ProviderKind
from agentflow_core.plugins.scope_levels import ScopeLevel

__all__ = ["ArtifactView", "ExtensionCheckError", "ExtensionCheckResult", "check_extension"]


class ExtensionCheckError(RuntimeError):
    """The extension failed offline composition or the child did not finish."""


@dataclass(frozen=True)
class ArtifactView:
    """A packaged view validated by Core against its example."""

    mdx_source: str
    example_data: dict[str, JsonValue]


@dataclass(frozen=True)
class ExtensionCheckResult:
    """Declarations owned by the requested extension. Missing names raise KeyError."""

    summary: str
    warnings: tuple[str, ...]
    levels: dict[str, tuple[ScopeLevel, ...]]
    sections: dict[str, SettingsSection]
    views: dict[str, ArtifactView]
    added: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def names(self, kind: str) -> tuple[str, ...]:
        """Return the sorted names the summary counts for ``kind`` (``"tool"``, ``"KB template"``), or ()."""
        return self.added.get(kind, ())

    def scope_levels(self, provider_id: str) -> tuple[ScopeLevel, ...]:
        """Return the typed hierarchy, or () for an absent or untyped level declaration."""
        return self.levels[provider_id]

    def settings_section(self, name: str) -> SettingsSection:
        return self.sections[name]

    def artifact_view(self, name: str) -> ArtifactView:
        return self.views[name]


_RESULT = TypeAdapter(ExtensionCheckResult | str)


def check_extension(
    module_name: str,
    *,
    providers: Mapping[ProviderKind, str] | None = None,
    pass_env: Sequence[str] = (),
    timeout: float = 90,
) -> ExtensionCheckResult:
    """Compose one descriptor without a database. Only explicitly named host variables are forwarded."""
    if not isinstance(module_name, str) or not all(part.isidentifier() for part in module_name.split(".")):
        raise ValueError("Expected one dotted Python module name")
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be a positive finite number of seconds")
    if isinstance(pass_env, str) or any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) for key in pass_env):
        raise ValueError("pass_env must contain environment variable names")
    env = {key: value for key in ("SYSTEMROOT", "WINDIR", *pass_env) if (value := envvars.read_env(key)) is not None}
    # A clean working directory keeps pydantic-settings away from the caller's .env.
    # Disable python-dotenv's separate search up the package directory tree too.
    env.update(
        AGENTFLOW_EXTENSION_MODULES=module_name,
        PYTHON_DOTENV_DISABLED="1",
        PYTHONPATH=os.pathsep.join(os.path.abspath(path) for path in sys.path if isinstance(path, str)),
        LITELLM_LOCAL_MODEL_COST_MAP="true",
    )
    if providers is not None:
        for kind, value in providers.items():
            if kind not in get_args(ProviderKind) or not isinstance(value, str) or not value or value.strip() != value:
                raise ValueError("Expected an exact provider kind and ID")
            env[f"AGENTFLOW_{kind.upper()}_PROVIDER"] = value

    with TemporaryDirectory() as directory:
        output = Path(directory) / "result.json"
        try:
            child = subprocess.run(
                [sys.executable, "-m", "agentflow_core.bootstrap.inspect_extension", str(output)],
                cwd=directory,
                env=env,
                timeout=timeout,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise ExtensionCheckError(f"Extension check timed out after {timeout} seconds") from None
        if child.returncode or not output.is_file():
            raise ExtensionCheckError(f"Extension check process exited with code {child.returncode} without a result")
        try:
            result = _RESULT.validate_json(output.read_bytes(), strict=True)
        except ValidationError:
            raise ExtensionCheckError("Invalid extension check result") from None
        if isinstance(result, str):
            raise ExtensionCheckError(result)
        return result
