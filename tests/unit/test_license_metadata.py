"""Every distribution built from this repository declares and carries the root license."""

import json
from pathlib import Path
import tomllib

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPDX_ID = "Apache-2.0"


@pytest.mark.parametrize("manifest", ["pyproject.toml", "packages/sdk-python/pyproject.toml"])
def test_python_distributions_declare_the_license(manifest: str) -> None:
    assert tomllib.loads((ROOT / manifest).read_text())["project"]["license"] == SPDX_ID


@pytest.mark.parametrize("manifest", ["packages/sdk-ts/package.json", "packages/cli/package.json", "web/package.json"])
def test_npm_packages_declare_the_license(manifest: str) -> None:
    assert json.loads((ROOT / manifest).read_text())["license"] == SPDX_ID


@pytest.mark.parametrize("package", ["packages/sdk-python", "packages/sdk-ts", "packages/cli"])
def test_separately_published_packages_carry_the_root_license_text(package: str) -> None:
    assert (ROOT / package / "LICENSE").read_text() == (ROOT / "LICENSE").read_text()


def test_docker_images_keep_the_license_files() -> None:
    patterns = (ROOT / ".dockerignore").read_text().splitlines()
    assert not [pattern for pattern in patterns if pattern.startswith(("LICENSE", "NOTICE"))]
