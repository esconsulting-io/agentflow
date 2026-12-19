"""Compile the test modules once, before the pytest-xdist workers start.

Every worker imports every test module it may have to run. On a fresh checkout none of them has bytecode, so every
worker parses the same two thousand files, rewrites their assertions and compiles them, at the same moment. That is
about a minute of CPU in each worker before its first test. The xdist controller does it once instead, spread over as
many processes as there will be workers, and the workers find pytest's own cached bytecode.

A later run in the same checkout finds that bytecode too, and has nothing to do here.
"""

from collections.abc import Iterator
import json
import multiprocessing
import os
from pathlib import Path
import subprocess
import sys

from _pytest.assertion import rewrite
import pytest

# Fewer stale modules than this are compiled faster by the workers than by new processes.
_WORTH_A_POOL = 100


class _Trace:
    """The one method of pytest's assertion state that writing the bytecode needs."""

    @staticmethod
    def trace(message: str) -> None:
        print(message, file=sys.stderr)


def _bytecode_path(module: Path) -> Path:
    return rewrite.get_cache_dir(module) / f"{module.stem}{rewrite.PYC_TAIL}"


def _is_compiled(module: Path) -> bool:
    """Whether pytest would use the bytecode there is: it compares the source's modification time and size."""
    try:
        with _bytecode_path(module).open("rb") as bytecode:
            header = bytecode.read(16)
    except OSError:
        return False
    source = module.stat()
    recorded = int.from_bytes(header[8:12], "little"), int.from_bytes(header[12:16], "little")
    return recorded == (int(source.st_mtime) & 0xFFFFFFFF, source.st_size & 0xFFFFFFFF)


def _selected_modules(config: pytest.Config) -> Iterator[Path]:
    patterns = config.getini("python_files")
    for argument in config.args:
        path = config.invocation_params.dir / argument.partition("::")[0]
        if path.is_dir():
            for pattern in patterns:
                yield from path.rglob(pattern)
        elif path.suffix == ".py":
            yield path


def compile_selected_tests(config: pytest.Config, workers: int) -> None:
    """Write pytest's bytecode for the selected test modules that have none yet."""
    if sys.dont_write_bytecode:
        return
    stale = [str(module) for module in set(_selected_modules(config)) if not _is_compiled(module)]
    if len(stale) < _WORTH_A_POOL:
        return
    # A process of its own: this one already has threads, which a fork must not copy.
    subprocess.run([sys.executable, __file__, str(workers)], input=json.dumps(stale), text=True, check=True)


def _compile(name: str) -> None:
    module = Path(name)
    try:
        source, code = rewrite._rewrite_test(module, None)
    except (SyntaxError, ValueError):
        return  # collecting the module reports it
    bytecode = _bytecode_path(module)
    bytecode.parent.mkdir(parents=True, exist_ok=True)
    rewrite._write_pyc(_Trace, code, source, bytecode)


if __name__ == "__main__":
    with multiprocessing.get_context("fork" if sys.platform == "linux" else None).Pool(int(sys.argv[1])) as pool:
        pool.map(_compile, sorted(json.load(sys.stdin), key=os.path.getsize, reverse=True), chunksize=4)
