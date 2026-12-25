"""Core locations in both a checkout and an installed distribution."""

from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent
# Isolated workers need the directory containing the package when running from an uninstalled checkout.
IMPORT_ROOT = PACKAGE_ROOT.parent

BUNDLED_ROOT = PACKAGE_ROOT / "bundled"
MIGRATIONS_ROOT = PACKAGE_ROOT / "migrations"
SANDBOX_ROOT = PACKAGE_ROOT / "sandbox"
CONFIG_ROOT = PACKAGE_ROOT / "config"

# Only for development files and checkout-relative diagnostics.
REPO_ROOT = IMPORT_ROOT
