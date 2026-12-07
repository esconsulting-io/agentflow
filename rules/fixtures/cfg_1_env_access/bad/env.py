import os
from os import getenv as read_env

A = os.getenv("A")  # expect: CFG-1/env-access
B = os.environ["B"]  # expect: CFG-1/env-access
D = read_env("D")  # expect: CFG-1/env-access
