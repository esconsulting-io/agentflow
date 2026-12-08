"""Exec a sandbox worker with its RPC frame pipe on fd 3 and its resource limits applied.

Run as ``python -I -S worker_launcher.py <frame_fd> [<RLIMIT_NAME>=<value> ...] -- <worker argv>``. The host
starts every subprocess sandbox worker through this file (``framework.tools.sandbox.channel``), so the limits
are in place before the runtime loads, without a ``preexec_fn`` in a threaded host. It imports only the standard
library and replaces itself with the worker.
"""

from __future__ import annotations

import os
import resource
import sys

FRAME_FD = 3


def _apply_limit(name: str, value: int) -> None:
    limit = getattr(resource, name)
    _soft, hard = resource.getrlimit(limit)
    ceiling = value if hard == resource.RLIM_INFINITY else min(value, hard)
    resource.setrlimit(limit, (ceiling, ceiling))


def main(arguments: list[str]) -> None:
    separator = arguments.index("--")
    frame_fd = int(arguments[0])
    argv = arguments[separator + 1 :]
    if not argv:
        raise SystemExit("worker_launcher: no worker argv after --")
    if frame_fd != FRAME_FD:
        os.dup2(frame_fd, FRAME_FD)
        os.close(frame_fd)
    os.set_inheritable(FRAME_FD, True)
    for spec in arguments[1:separator]:
        name, _, value = spec.partition("=")
        if not name.startswith("RLIMIT_"):
            raise SystemExit(f"worker_launcher: not a resource limit: {spec!r}")
        _apply_limit(name, int(value))
    os.execv(argv[0], argv)


if __name__ == "__main__":
    main(sys.argv[1:])
