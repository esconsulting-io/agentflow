#!/usr/bin/env python3
"""Run a command that inherits loopback ports already bound for its servers.

    scripts/reserve_ports.py <NAME>... -- <command...>

Binds one free loopback TCP port per NAME and replaces this process with the command, which gets each socket as
``<NAME>_FD`` and its number as ``<NAME>_PORT``. The server takes over that socket (``uvicorn --fd``), so the port is
never free between choosing it and serving on it. Until a server listens on it, connections are refused.
"""

import os
import socket
import sys


def main(argv: list[str]) -> None:
    names, command = argv[: argv.index("--")], argv[argv.index("--") + 1 :]
    environment = dict(os.environ)
    sockets = []  # referenced until exec, which would otherwise find them closed
    for name in names:
        reserved = socket.socket()
        reserved.bind(("127.0.0.1", 0))
        reserved.set_inheritable(True)
        sockets.append(reserved)
        environment[f"{name}_FD"] = str(reserved.fileno())
        environment[f"{name}_PORT"] = str(reserved.getsockname()[1])
    os.execvpe(command[0], command, environment)


if __name__ == "__main__":
    main(sys.argv[1:])
