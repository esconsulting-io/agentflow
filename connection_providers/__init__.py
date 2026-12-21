"""Temporary entry point for pre-move imports."""

from importlib import import_module
import sys

from agentflow_core._legacy_names import new_name

sys.modules[__name__] = import_module(new_name(__name__))
