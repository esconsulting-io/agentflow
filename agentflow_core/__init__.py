"""AgentFlow Core."""

from pathlib import Path
import sys

from agentflow_core._exports import __all__ as __all__, __getattr__ as __getattr__

if Path(__file__).resolve().parent in (Path(entry).resolve() for entry in sys.path if isinstance(entry, str)):
    raise ImportError("Remove the agentflow_core directory from sys.path and add its parent instead")
