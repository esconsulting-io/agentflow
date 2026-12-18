import json
from pathlib import Path
import subprocess
import sys

SCRIPT = Path(__file__).parents[3] / "scripts" / "reserve_ports.py"
COMMAND = """
import json, os, socket
port = int(os.environ["API_PORT"])
def outcome(action):
    try:
        action()
    except OSError as error:
        return type(error).__name__
    return "ok"
def claim():
    with socket.socket() as other:
        other.bind(("127.0.0.1", port))
def connect():
    socket.create_connection(("127.0.0.1", port), timeout=5).close()
before = outcome(claim), outcome(connect)
socket.socket(fileno=int(os.environ["API_FD"])).listen()
server = socket.socket(fileno=os.dup(int(os.environ["WORKER_FD"])))
server.listen()
print(json.dumps([before, server.getsockname()[1] == int(os.environ["WORKER_PORT"]) != port]))
"""


def test_command_inherits_ports_nothing_else_can_claim():
    """Fails if a reserved port is free before its server listens, or its socket doesn't reach the command."""
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "API", "WORKER", "--", sys.executable, "-c", COMMAND],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    assert json.loads(result.stdout) == [["OSError", "ConnectionRefusedError"], True]
