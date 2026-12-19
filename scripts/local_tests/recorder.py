"""pytest plugin that records which functions each test enters and which files it reads.

``.github/workflows/test-map.yml`` runs every test with it, and ``test_map.py`` turns the recordings into the map that
``make test-changed`` selects with. It needs Python 3.12: ``sys.monitoring`` reports each function once per test and
costs nothing after that, in every thread and greenlet.

``python scripts/local_tests/recorder.py`` installs it into the environment it runs in, with a ``.pth`` file that loads
it in every Python process a test starts. It uses only the standard library, so it can load there first.
"""

from __future__ import annotations

from collections.abc import Iterator
import json
import os
from pathlib import Path
import subprocess
import sys
import sysconfig
import threading
from types import CodeType
from typing import Any

MODULE = "agentflow_test_recorder"
OUTPUT_ENV = "AGENTFLOW_TEST_RECORDINGS"
ROOT_ENV = "AGENTFLOW_TEST_RECORDINGS_ROOT"
CURRENT_TEST_ENV = "PYTEST_CURRENT_TEST"
# In place of a function's name: the test read the file.
READ = "<file>"
# In place of a test's name: what loading one test module did, and what ran outside any test.
LOAD = "<load>"
OUTSIDE = "<outside>"

_TOOL = 3
_PTH = (
    f"import os; os.environ.get({OUTPUT_ENV!r}) and os.environ.get({CURRENT_TEST_ENV!r})"
    f" and __import__({MODULE!r}).record_child()\n"
)

Entry = tuple[str, str]


def _opened_by_python() -> bool:
    """Whether an import or a traceback opens this source file, not a test that reads code as text."""
    try:
        frame = sys._getframe(2)
    except ValueError:
        return True  # No Python code runs yet: the interpreter opens the script it was given.
    for _ in range(12):
        if frame is None:
            return False
        name = frame.f_code.co_filename
        if name.startswith("<frozen importlib") or name.endswith(("/linecache.py", "/rewrite.py", "/tokenize.py")):
            return True
        frame = frame.f_back
    return False


class Recorder:
    def __init__(self, root: str, output: str) -> None:
        self.root = root.rstrip("/") + "/"
        self.output = output
        self.current: set[Entry] = set()
        self.entries: dict[Entry, int] = {}
        self.tests: dict[str, set[int]] = {}
        self.collected: list[str] = []
        self.failed: set[str] = set()
        self.stream: int | None = None
        self.lock = threading.Lock()

    def start(self) -> None:
        monitoring = sys.monitoring
        monitoring.use_tool_id(_TOOL, MODULE)
        monitoring.register_callback(_TOOL, monitoring.events.PY_START, self.entered)
        monitoring.set_events(_TOOL, monitoring.events.PY_START)
        sys.addaudithook(self.audit)
        _keep_recording_children()

    def entered(self, code: CodeType, _offset: int) -> object:
        path = code.co_filename
        if path.startswith(self.root) and "/.venv/" not in path:
            self.add((path[len(self.root) :], code.co_qualname.partition(".<locals>")[0]))
        return sys.monitoring.DISABLE

    def audit(self, event: str, arguments: tuple[Any, ...]) -> None:
        if event != "open":
            return
        path, _, flags = arguments
        path = os.fspath(path) if isinstance(path, os.PathLike) else path
        if not isinstance(path, str) or (isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR)):
            return
        path = os.path.abspath(path)
        if not path.startswith(self.root) or path.startswith((self.root + ".", self.output)) or path.endswith(".pyc"):
            return
        if not (path.endswith(".py") and _opened_by_python()):
            self.add((path[len(self.root) :], READ))

    def add(self, entry: Entry) -> None:
        if self.stream is None:
            self.current.add(entry)
        else:
            # A child can be killed at any moment, so it writes each entry at once.
            os.write(self.stream, (json.dumps(entry) + "\n").encode())

    def take(self, name: str) -> None:
        """Give what was recorded since the last call to ``name``, and report every function again from here."""
        with self.lock:
            taken, self.current = self.current, set()
        ids = {self.entries.setdefault(entry, len(self.entries)) for entry in taken}
        self.tests.setdefault(name, set()).update(ids)
        sys.monitoring.restart_events()

    def save(self) -> None:
        sys.monitoring.set_events(_TOOL, 0)
        os.makedirs(self.output, exist_ok=True)
        recorded = {
            "entries": list(self.entries),
            "tests": {name: sorted(ids) for name, ids in self.tests.items()},
            "collected": self.collected,
            "failed": sorted(self.failed),
        }
        with open(f"{self.output}/{os.getpid()}.json", "w", encoding="utf-8") as stream:
            json.dump(recorded, stream)


def _keep_recording_children() -> None:
    """Some tests give a child process a minimal environment. Add back only what the recording needs."""
    original = subprocess.Popen.__init__

    def start(self: subprocess.Popen, *args: Any, **kwargs: Any) -> None:
        if kwargs.get("env") is not None:
            kept = {name: os.environ[name] for name in (OUTPUT_ENV, ROOT_ENV, CURRENT_TEST_ENV) if name in os.environ}
            kwargs["env"] = {**kwargs["env"], **kept}
        original(self, *args, **kwargs)

    subprocess.Popen.__init__ = start  # type: ignore[method-assign]


_recorder: Recorder | None = None


def record_child() -> None:
    """Called by the ``.pth`` file in a process that a test started."""
    global _recorder  # noqa: PLW0603 - one per process
    if _recorder is not None:
        return
    _recorder = Recorder(os.environ[ROOT_ENV], os.environ[OUTPUT_ENV])
    os.makedirs(_recorder.output, exist_ok=True)
    name = f"{_recorder.output}/{os.getpid()}-{os.urandom(4).hex()}.jsonl"
    _recorder.stream = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_APPEND)
    test = os.environ[CURRENT_TEST_ENV].rpartition(" (")[0]
    os.write(_recorder.stream, (json.dumps(test) + "\n").encode())
    _recorder.start()


def install() -> None:
    packages = Path(sysconfig.get_path("purelib"))
    (packages / f"{MODULE}.py").write_text(Path(__file__).read_text(encoding="utf-8"), encoding="utf-8")
    (packages / f"{MODULE}.pth").write_text(_PTH, encoding="utf-8")


if "pytest" in sys.modules and not os.environ.get(CURRENT_TEST_ENV) and OUTPUT_ENV in os.environ:
    import pytest

    _recorder = Recorder(os.environ[ROOT_ENV], os.environ[OUTPUT_ENV])
    _recorder.start()

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_make_collect_report(collector: pytest.Collector) -> Iterator[None]:
        if not isinstance(collector, pytest.Module):
            return (yield)
        _recorder.take(OUTSIDE)
        try:
            return (yield)
        finally:
            _recorder.take(LOAD + collector.nodeid)

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_protocol(item: pytest.Item) -> Iterator[None]:
        _recorder.take(OUTSIDE)
        try:
            return (yield)
        finally:
            _recorder.take(item.nodeid)

    def pytest_collection_finish(session: pytest.Session) -> None:
        _recorder.collected = [item.nodeid for item in session.items]

    def pytest_runtest_logreport(report: pytest.TestReport) -> None:
        if report.failed:
            _recorder.failed.add(report.nodeid)

    @pytest.hookimpl(tryfirst=True)
    def pytest_sessionfinish() -> None:
        _recorder.take(OUTSIDE)
        _recorder.save()


if __name__ == "__main__":
    install()
