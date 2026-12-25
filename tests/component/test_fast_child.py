"""A child forked by ``tests/fixtures/fast_child.py`` is the process a cold ``python`` start would have been.

The crash, restart and startup tests rest on that. They fail here first when a forked child keeps something of the
process it came from.
"""

import asyncio
import os
from pathlib import Path
import signal
import subprocess
import sys

import pytest

from tests.fixtures import fast_child
from tests.fixtures.fast_child import FastChild, create_fast_child, run_fast_child

_ROOT = Path(__file__).resolve().parents[2]
_DESCRIBE = """import json, os, signal, sys, threading
print(json.dumps({
    "name": __name__, "argv": sys.argv, "path": sys.path, "cwd": os.getcwd(), "probe": os.environ.get("CHILD_PROBE"),
    "environment": sorted(name for name in os.environ if name != "LC_CTYPE"), "stdin": sys.stdin.read(),
    "framework": "framework" in sys.modules, "threads": threading.active_count(),
    "sigint": signal.getsignal(signal.SIGINT) is signal.default_int_handler,
    "sigchld": str(signal.getsignal(signal.SIGCHLD)),
}))
print("to stderr", file=sys.stderr)
sys.exit(int(sys.argv[-1]))
"""


@pytest.mark.parametrize("entry", ["code", "module", "script"])
def test_a_forked_child_sees_what_a_cold_process_sees(tmp_path: Path, entry: str) -> None:
    (tmp_path / "described_child.py").write_text(_DESCRIBE)
    command = {
        "code": ["-c", _DESCRIBE],
        "module": ["-m", "described_child"],
        "script": ["described_child.py"],
    }[entry]
    environment = {**os.environ, "PYTHONPATH": str(_ROOT), "CHILD_PROBE": "child"}

    cold = subprocess.run(
        [sys.executable, *command, "first", "7"],
        cwd=tmp_path,
        env=environment,
        stdin=subprocess.DEVNULL,
        text=True,
        capture_output=True,
        timeout=60,
    )
    forked = run_fast_child(*command, "first", "7", warm=False, cwd=tmp_path, env=environment, timeout=60)

    assert (forked.returncode, forked.stdout, forked.stderr) == (cold.returncode, cold.stdout, cold.stderr)
    assert cold.returncode == 7


@pytest.mark.skipif(sys.platform != "linux", reason="Children are only forked on Linux")
async def test_a_killed_child_is_gone_when_the_wait_returns() -> None:
    child = await create_fast_child(
        "-c",
        "import atexit, time\natexit.register(print, 'cleaned up')\nprint('up', flush=True)\ntime.sleep(60)",
        warm=False,
        cwd=_ROOT,
        env=os.environ,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    assert isinstance(child, FastChild)
    assert child.stdout is not None
    assert await child.stdout.readline() == b"up\n"

    child.kill()

    assert await child.wait() == -signal.SIGKILL
    assert await child.stdout.read() == b""
    assert not Path(f"/proc/{child.pid}").exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Children are only forked on Linux")
@pytest.mark.parametrize(
    ("module", "identity", "shares_imports"),
    [
        ("agentflow_core.batch.job_store", "PROCESS_CLAIM_OWNER_ID", True),
        # Bound as a default argument too, so no fork can be given its own: these children import it themselves.
        ("agentflow_core.agent_mcp.run_service", "_PROCESS_OWNER_ID", False),
    ],
)
def test_children_never_share_a_process_identity(
    tmp_path: Path, module: str, identity: str, shares_imports: bool
) -> None:
    script = tmp_path / "identity.py"
    script.write_text(
        f"import importlib, os, sys\nloaded = {module!r} in sys.modules\nmodule = importlib.import_module({module!r})\n"
        f"if __name__ == '__main__':\n    print(loaded, module.{identity})\n"
    )
    environment = {**os.environ, "PYTHONPATH": str(_ROOT)}

    children = [
        run_fast_child(str(script), warm=True, cwd=_ROOT, env=environment, timeout=60).stdout.split() for _ in range(2)
    ]

    assert [loaded for loaded, _ in children] == [str(shares_imports)] * 2
    assert children[0][1] != children[1][1]


@pytest.mark.skipif(sys.platform != "linux", reason="Children are only forked on Linux")
async def test_a_child_does_not_wait_for_the_imports_of_another(tmp_path: Path) -> None:
    (tmp_path / "slow_child.py").write_text(
        "import pathlib, time\npathlib.Path('importing').touch()\n"
        "while not pathlib.Path('go').exists():\n    time.sleep(0.01)\nprint('imported')\n"
    )
    children = [
        asyncio.create_task(
            create_fast_child(
                "-m",
                "slow_child",
                warm=True,
                cwd=tmp_path,
                env=os.environ,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
        )
        for _ in range(2)
    ]
    try:
        async with asyncio.timeout(60):
            while not (tmp_path / "importing").exists():
                await asyncio.sleep(0.01)

        other = await asyncio.to_thread(
            run_fast_child, "-c", "print('done')", warm=False, cwd=_ROOT, env=os.environ, timeout=60
        )

        assert other.stdout == "done\n"
        assert not any(child.done() for child in children)
    finally:
        (tmp_path / "go").touch()
    for child in await asyncio.wait_for(asyncio.gather(*children), 60):
        assert await asyncio.wait_for(child.communicate(), 60) == (b"imported\n", None)


@pytest.mark.skipif(sys.platform != "linux", reason="Children are only forked on Linux")
@pytest.mark.parametrize(
    ("read_at_import", "shares_imports"),
    [("os.environ.get('CHILD_TENANT')", False), ("'CHILD_TENANT' in os.environ", False), ("None", True)],
)
def test_children_share_imports_only_if_those_did_not_read_what_varies(
    tmp_path: Path, read_at_import: str, shares_imports: bool
) -> None:
    (tmp_path / "varying_child.py").write_text(
        f"import os\nREAD = {read_at_import}\n"
        "if __name__ == '__main__':\n"
        "    import varying_import\n    print(varying_import.PID != os.getpid(), os.environ['CHILD_TENANT'])\n"
        "else:\n    import varying_import\n"
    )
    (tmp_path / "varying_import.py").write_text("import os\nPID = os.getpid()\n")

    outputs = [
        run_fast_child(
            "-m",
            "varying_child",
            warm=True,
            varies=("CHILD_TENANT",),
            cwd=tmp_path,
            env={**os.environ, "CHILD_TENANT": tenant},
            timeout=60,
        ).stdout
        for tenant in ("first", "second")
    ]

    assert outputs == [f"{shares_imports} first\n", f"{shares_imports} second\n"]


@pytest.mark.parametrize("cold", [True, False])
async def test_a_child_that_ends_before_it_is_ready_fails_the_test(cold: bool) -> None:
    with pytest.raises(AssertionError, match=r"ended with 3 before it was ready:\nno database"):
        await create_fast_child(
            "-c",
            "print('no database')\nraise SystemExit(3)",
            warm=False,
            cold=cold,
            reports_ready=True,
            cwd=_ROOT,
            env=os.environ,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )


async def test_a_child_that_never_becomes_ready_fails_the_test(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fast_child, "_START_SECONDS", 1)

    with pytest.raises(AssertionError, match=r"ended with -9 before it was ready:\n\(not ready after 1 s\)"):
        await create_fast_child(
            "-c",
            "import time\ntime.sleep(60)",
            warm=False,
            cold=True,
            reports_ready=True,
            cwd=_ROOT,
            env=os.environ,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )


async def test_the_output_after_the_ready_report_is_left_to_the_test() -> None:
    child = await create_fast_child(
        "-c",
        "from tests.fixtures.fast_child import report_ready\nprint('before')\nreport_ready()\nprint('after')",
        warm=False,
        reports_ready=True,
        cwd=_ROOT,
        env=os.environ,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )

    assert await child.communicate() == (b"after\n", None)
