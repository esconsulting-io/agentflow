"""Write down which files this process read, for ``scripts/local_tests/kept_databases.py``.

Python runs this at startup when the directory is on ``PYTHONPATH``. ``AGENTFLOW_TEST_BUILD_INPUTS`` names a directory
to write to; child processes inherit both.
"""

import atexit
import json
import os
import sys

_DIRECTORY = os.environ.get("AGENTFLOW_TEST_BUILD_INPUTS")
_opened: set[str] = set()
_listed: set[str] = set()


def _audit(event: str, arguments: tuple) -> None:
    if event == "open" and isinstance(arguments[0], (str, os.PathLike)):
        _opened.add(os.path.abspath(arguments[0]))
    elif event in ("os.listdir", "os.scandir") and not isinstance(arguments[0], int):
        _listed.add(os.path.abspath(os.fsdecode(arguments[0] or ".")))


def _write() -> None:
    # A module loaded from a .pyc file never opens its source.
    sources = {source for module in [*sys.modules.values()] if (source := getattr(module, "__file__", None))}
    os.makedirs(_DIRECTORY, exist_ok=True)
    with open(f"{_DIRECTORY}/{os.getpid()}.json", "w", encoding="utf-8") as stream:
        json.dump({"files": sorted(_opened | sources), "directories": sorted(_listed)}, stream)


if _DIRECTORY:
    sys.addaudithook(_audit)
    atexit.register(_write)
