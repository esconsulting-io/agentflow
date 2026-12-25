"""Compatibility launcher for agentflow_core.scripts.report_database_query_telemetry."""

from importlib import import_module
import runpy
import sys

if __name__ == "__main__":
    runpy.run_module("agentflow_core.scripts.report_database_query_telemetry", run_name="__main__")
else:
    sys.modules[__name__] = import_module("agentflow_core.scripts.report_database_query_telemetry")
