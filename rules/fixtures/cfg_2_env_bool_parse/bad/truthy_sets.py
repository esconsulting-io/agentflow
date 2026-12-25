import os

from agentflow_core.config import environment as envvars

TRACING = envvars.DD_TRACE_ENABLED.get("").lower() == "true"  # expect: CFG-2/env-bool-parse
LLMOBS = envvars.DD_LLMOBS_ENABLED.get("").strip().lower() in {"1", "true", "yes", "on"}  # expect: CFG-2/env-bool-parse
DEBUG = bool(os.getenv("APP_DEBUG"))  # expect: CFG-2/env-bool-parse
ECHO = os.environ.get("DB_ECHO", "false") in ("1", "t")  # expect: CFG-2/env-bool-parse
VERBOSE = os.environ["VERBOSE"] == "yes"  # expect: CFG-2/env-bool-parse
