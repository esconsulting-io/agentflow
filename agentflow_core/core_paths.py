"""Core locations in both a checkout and an installed distribution."""

from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent
# Isolated workers need the directory containing the package when running from an uninstalled checkout.
IMPORT_ROOT = PACKAGE_ROOT.parent

# These are siblings of framework until Core moves into one package.
BUNDLED_ROOT = IMPORT_ROOT
MIGRATIONS_ROOT = IMPORT_ROOT / "agentflow_core" / "migrations"
SANDBOX_ROOT = IMPORT_ROOT / "sandbox"
CONFIG_ROOT = IMPORT_ROOT / "config"

# Only for development files and checkout-relative diagnostics.
REPO_ROOT = IMPORT_ROOT
