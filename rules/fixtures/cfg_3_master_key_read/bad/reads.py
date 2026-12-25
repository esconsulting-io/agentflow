import os

from agentflow_core.config import environment as envvars

KEY = envvars.ENCRYPTION_KEY.get()  # expect: CFG-3/master-key-read
RAW = os.getenv("ENCRYPTION_KEY")  # expect: CFG-3/master-key-read
DIRECT = os.environ["ENCRYPTION_KEY"]  # expect: CFG-3/master-key-read
