"""Distribution-level regressions for customer-owned Xplor modules."""

from importlib.util import find_spec
from pathlib import Path

import pytest

from framework.skills.defaults import load_skill_defaults

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.mark.parametrize(
    "module_name",
    [
        "clients.xplor_contracts",
        "demos.atscale_bmw",
        "demos.xplor_mariana_tek",
    ],
)
def test_core_distribution_does_not_ship_customer_modules(module_name: str) -> None:
    try:
        module_spec = find_spec(module_name)
    except ModuleNotFoundError:
        module_spec = None

    assert module_spec is None


def test_core_skill_catalog_does_not_ship_xplor_customer_content(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XPLOR_DEMO_ENABLED", "1")

    skill_names = {skill.name for skill in load_skill_defaults(strict=True)}

    assert "xplor-mariana-tek" not in skill_names


def test_namespace_default_upgrade_requires_an_explicit_compatibility_override() -> None:
    env_sample = Path(".env.sample").read_text(encoding="utf-8")

    assert "previously relied on an implicit" in env_sample
    assert "must set both values explicitly before starting this" in env_sample
    assert "# BUCKET_PREFIX=agentflow" in env_sample
    assert "# AGENTFLOW_SECRET_PREFIX=agentflow" in env_sample
