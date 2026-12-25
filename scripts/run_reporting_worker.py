"""Compatibility launcher for agentflow_core.scripts.run_reporting_worker."""

from importlib import import_module
import runpy
import sys

if __name__ == "__main__":
    runpy.run_module("agentflow_core.scripts.run_reporting_worker", run_name="__main__")
else:
    sys.modules[__name__] = import_module("agentflow_core.scripts.run_reporting_worker")
