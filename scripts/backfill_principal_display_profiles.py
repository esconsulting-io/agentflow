"""Compatibility launcher for agentflow_core.scripts.backfill_principal_display_profiles."""

from importlib import import_module
import runpy
import sys

if __name__ == "__main__":
    runpy.run_module("agentflow_core.scripts.backfill_principal_display_profiles", run_name="__main__")
else:
    sys.modules[__name__] = import_module("agentflow_core.scripts.backfill_principal_display_profiles")
