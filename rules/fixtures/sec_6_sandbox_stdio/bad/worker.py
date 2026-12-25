# path: agentflow_core/tools/sandbox/example_worker.py
import json
import os
import selectors  # expect: SEC-6/sandbox-stdio
import subprocess


def start(argv):
    return subprocess.Popen(argv, stdout=subprocess.PIPE)  # expect: SEC-6/sandbox-stdio


def next_message(process):
    return json.loads(process.stdout.readline())  # expect: SEC-6/sandbox-stdio


def drain(process):
    return process.stderr.read()  # expect: SEC-6/sandbox-stdio


def chunk(fd):
    return os.read(fd, 65536)  # expect: SEC-6/sandbox-stdio
