"""Admission budget for whole process trees, including nested workers."""

from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import os
from pathlib import Path
import subprocess
import time

GIB = 1 << 30


@dataclass(frozen=True)
class Allocation:
    cpus: int
    gib: int

    @property
    def workers(self) -> int:
        # Leave space for the controller, services and cold imports.
        return max(1, min(4, self.cpus, (self.gib - 8) // 4 if self.gib >= 20 else (self.gib - 4) // 8))

    def pytest_plan(self, check: dict) -> tuple[int, int]:
        tier = check["name"].upper()
        key = f"PREFLIGHT_{tier}_WORKERS"
        workers = ceiling(key, min(self.workers, check["workers"]))
        partitions = check["partitions"]
        if tier == "INTEGRATION" and self.gib < 24:
            partitions = check["constrained_partitions"]
        if tier != "CHANGED":
            key = f"PREFLIGHT_{tier}_PARTITIONS"
            partitions = int(os.getenv(key, partitions))
            if partitions < 1:
                raise ValueError(f"{key} must be positive")
        return workers, partitions

    def environment(self) -> dict[str, str]:
        return {
            "PREFLIGHT_CPUS": str(self.cpus),
            "PREFLIGHT_MEMORY_GIB": str(self.gib),
            "CARGO_BUILD_JOBS": str(self.cpus),
            "RAYON_NUM_THREADS": str(self.cpus),
            "OMP_NUM_THREADS": "1",
            "OPENBLAS_NUM_THREADS": "1",
        }


def limits() -> Allocation:
    cpus = os.cpu_count() or 1
    if hasattr(os, "sched_getaffinity"):
        cpus = min(cpus, len(os.sched_getaffinity(0)))
    if os.uname().sysname == "Darwin":
        memory = int(subprocess.check_output(["sysctl", "-n", "hw.memsize"]))
    else:
        memory = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
        root = Path("/sys/fs/cgroup")
        for line in Path("/proc/self/cgroup").read_text().splitlines():
            if not line.startswith("0::/"):
                continue
            group = root / line[4:]
            while group.is_relative_to(root):
                if (group / "cpu.max").exists():
                    quota, period = (group / "cpu.max").read_text().split()
                    if quota != "max":
                        cpus = min(cpus, int(quota) // int(period))
                if (group / "memory.max").exists():
                    limit = (group / "memory.max").read_text().strip()
                    if limit != "max":
                        memory = min(memory, int(limit))
                group = group.parent
    try:
        docker = subprocess.check_output(
            ["docker", "info", "--format", "{{.NCPU}} {{.MemTotal}}"], stderr=subprocess.DEVNULL, timeout=10
        )
        cores, ram = map(int, docker.split())
    except (OSError, subprocess.SubprocessError, ValueError):
        # Host-only checks can still run without a daemon.
        cores, ram = 1, 8 * GIB
    return Allocation(max(1, min(cpus, cores) - 1), max(1, min(memory, ram) // GIB * 7 // 8))


def ceiling(key: str, maximum: int) -> int:
    value = int(os.environ.get(key, maximum))
    if value < 1:
        raise ValueError(f"{key} must be positive")
    return min(maximum, value)


@contextmanager
def capacity(*, exclusive=False):
    # Cooperating worktrees share two fixed halves on large machines. Smaller
    # machines queue behind an exclusive lock. Kernel releases on process exit.
    available = limits()
    slots = 2 if not exclusive and available.cpus >= 8 and available.gib >= 48 else 1
    budget = Allocation(
        ceiling("PREFLIGHT_CPUS", available.cpus // slots),
        ceiling("PREFLIGHT_MEMORY_GIB", available.gib // slots),
    )
    directory = Path.home() / ".cache" / "agentflow" / "preflight"
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "host").open("a") as host:
        fcntl.flock(host, fcntl.LOCK_EX if slots == 1 else fcntl.LOCK_SH)
        while True:
            for index in range(slots):
                with (directory / str(index)).open("a") as lock:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        continue
                    yield budget
                    return
            time.sleep(0.2)
