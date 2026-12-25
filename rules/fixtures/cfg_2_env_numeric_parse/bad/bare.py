import os

from agentflow_core.config import environment as envvars

LIMIT = int(os.getenv("LIMIT", "10"))  # expect: CFG-2/env-numeric-parse
RATIO = float(os.environ.get("RATIO", "0.5"))  # expect: CFG-2/env-numeric-parse
PORT = int(envvars.DD_DOGSTATSD_PORT.get("8125"))  # expect: CFG-2/env-numeric-parse
DEADLINE = float(os.getenv("DEADLINE") or "0")  # expect: CFG-2/env-numeric-parse
