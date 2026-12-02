"""Rehearse the candidate's migrations from each published baseline before the release is tagged.

For every baseline the rehearsal downloads the published release, checks its bytes against its `core-release.json`,
installs it and the candidate into separate clean environments outside the checkout, migrates a fresh disposable
database to the baseline's head with the baseline's own `agentflow-migrate-tenants`, upgrades that database with the
candidate's `agentflow-migrate-tenants`, and then starts the baseline's `agentflow-serve` on the upgraded database to
see whether the previous version still becomes ready (`/ready`) on the new schema.

A failed upgrade fails the rehearsal (the JSON is still written first). A baseline that cannot start on the new
schema, or an applied revision that declares `backward_compatible = False`, only marks the cut migration-risky.

Usage (the release cut runs this after building the candidate, with Postgres and Redis service containers):

    python scripts/release/rehearse.py --candidate-dir dist/release --baseline 0.3.0a214 [--baseline ...] \\
        --admin-database-url postgresql://postgres:postgres@localhost:5432/postgres \\
        --redis-url redis://localhost:6379/0 --output dist/rehearsal.json

Only the standard library is used: the script runs with the runner's plain `python`. It needs `uv` and an
authenticated `gh` (GH_TOKEN) on PATH.
"""

import argparse
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
from urllib.parse import urlsplit, urlunsplit
import urllib.request

REPOSITORY = Path(__file__).resolve().parents[2]
RELEASE_REPOSITORY = "esconsulting-io/agentflow"
MANIFEST = "core-release.json"
REQUIREMENTS = "core-requirements.txt"
VERSION = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)(?:(?:a|rc|\.dev)[1-9][0-9]*)?")
LOG_TAIL_LINES = 40

# The installed runtime's environment for migrate and serve, as in release-cut.yml's "Verify installed runtime",
# minus AGENTFLOW_ALLOW_NO_DATABASE (a database is required here). Core only: no extension modules.
# PLATFORM_LLM_API_KEY_SOURCE=environment keeps the post-migration catalog sync away from AWS Secrets Manager.
RUNTIME_ENV = {
    "AGENTFLOW_EXTENSION_MODULES": "",
    "CUSTOMER_TOOLKITS_ENABLED": "false",
    "DD_TRACE_ENABLED": "false",
    "ENVIRONMENT": "development",
    "LITELLM_LOCAL_MODEL_COST_MAP": "true",
    "PLATFORM_LLM_API_KEY_SOURCE": "environment",
}
INHERITED_ENV = ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "SSL_CERT_FILE")

# Run by an installed environment's interpreter (`python -I -c`), so they use that package and its psycopg.
CORE_HEAD = (
    "import json\n"
    "from framework.extensions.migrations import build_migration_plan\n"
    "plan = build_migration_plan([])\n"
    "print(json.dumps({target.target_id: target.head for target in plan.targets}))\n"
)
PENDING = (
    "import json, sys\n"
    "from framework.extensions.migrations import build_migration_plan, pending_revisions\n"
    "core = build_migration_plan([]).targets[0]\n"
    "steps = pending_revisions(core, [sys.argv[1]])\n"
    "print(json.dumps([[step.revision, step.backward_compatible] for step in steps]))\n"
)
RECREATE_DATABASE = (
    "import os, sys, psycopg\n"
    "from psycopg import sql\n"
    "name = sql.Identifier(sys.argv[1])\n"
    "with psycopg.connect(os.environ['REHEARSAL_ADMIN_URL'], autocommit=True) as conn:\n"
    "    conn.execute(sql.SQL('DROP DATABASE IF EXISTS {} WITH (FORCE)').format(name))\n"
    "    if sys.argv[2] == 'create':\n"
    "        conn.execute(sql.SQL('CREATE DATABASE {}').format(name))\n"
)
DATABASE_REVISION = (
    "import os, psycopg\n"
    "with psycopg.connect(os.environ['REHEARSAL_DATABASE_URL']) as conn:\n"
    "    print(','.join(sorted(row[0] for row in conn.execute('SELECT version_num FROM alembic_version'))))\n"
)


class RehearsalError(RuntimeError):
    """One rehearsal step could not complete; the message says which and why."""


@dataclass(frozen=True)
class Installed:
    """A release installed into its own environment."""

    version: str
    venv: Path
    head: str

    @property
    def python(self) -> Path:
        return self.venv / "bin" / "python"

    def command(self, name: str) -> Path:
        return self.venv / "bin" / name


# Pure logic


def dedupe_baselines(values: Iterable[str], *, candidate_version: str | None = None) -> list[str]:
    """Validate baseline versions (no leading `v`) and drop repeats, keeping the first order."""
    baselines: list[str] = []
    for raw in values:
        version = raw.strip()
        if not VERSION.fullmatch(version):
            raise RehearsalError(f"Baseline {raw!r} is not a release version such as 0.3.0a214 or 0.3.0rc1")
        if version == candidate_version:
            raise RehearsalError(f"Baseline {version} is the candidate itself")
        if version not in baselines:
            baselines.append(version)
    return baselines


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_release_files(directory: Path, *, version: str | None = None) -> tuple[dict, Path]:
    """Check every file `core-release.json` lists against its sha256 and return the manifest and the wheel.

    The manifest must name exactly one wheel and the requirements file, every listed file must be present with the
    recorded hash, and `version` (when given) must match the manifest.
    """
    manifest_path = directory / MANIFEST
    if not manifest_path.is_file():
        raise RehearsalError(f"{directory} has no {MANIFEST}")
    manifest = json.loads(manifest_path.read_text())
    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        raise RehearsalError(f"{MANIFEST} in {directory} has no files map")
    if version is not None and manifest.get("version") != version:
        raise RehearsalError(f"{MANIFEST} in {directory} is for {manifest.get('version')!r}, expected {version}")
    wheels = [name for name in files if name.endswith(".whl")]
    if len(wheels) != 1 or REQUIREMENTS not in files:
        raise RehearsalError(f"{MANIFEST} must list exactly one wheel and {REQUIREMENTS}; found {sorted(files)}")
    for name, expected in sorted(files.items()):
        path = directory / name
        if Path(name).name != name or not path.is_file():
            raise RehearsalError(f"{name} listed in {MANIFEST} is missing from {directory}")
        actual = sha256_file(path)
        if actual != expected:
            raise RehearsalError(f"{name} sha256 is {actual}, but {MANIFEST} records {expected}")
    return manifest, directory / wheels[0]


def classify(baselines: Sequence[Mapping]) -> dict[str, object]:
    """Fail on any failed upgrade; mark risky when a rehearsed baseline cannot run on the upgraded schema."""
    failed = any(baseline["upgrade"] != "passed" for baseline in baselines)
    risky = any(
        baseline["upgrade"] == "passed"
        and (baseline["previous_starts_on_new_schema"] is not True or baseline["backward_incompatible_revisions"])
        for baseline in baselines
    )
    return {"result": "failed" if failed else "passed", "migration_risky": risky}


def build_report(candidate: Mapping[str, object], baselines: Sequence[Mapping]) -> dict[str, object]:
    return {"schema_version": 1, "candidate": dict(candidate), "baselines": list(baselines), **classify(baselines)}


def _cell(value: object, limit: int = 300) -> str:
    """One table cell: the first line, shortened (the JSON keeps the full text), with pipes escaped."""
    text = str(value).strip().splitlines()[0] if str(value).strip() else ""
    if len(text) > limit:
        text = text[: limit - 3] + "..."
    return text.replace("|", "\\|")


def render_summary(report: Mapping) -> str:
    """Markdown for the job summary and stdout."""
    candidate = report["candidate"]
    lines = [
        f"## Migration rehearsal for {candidate.get('version')}: {report['result']}",
        "",
        f"- Candidate head: `{candidate.get('head')}`",
        f"- Migration-risky: **{'yes' if report['migration_risky'] else 'no'}**",
    ]
    if candidate.get("error"):
        lines.append(f"- Candidate error: {_cell(candidate['error'])}")
    baselines = report["baselines"]
    if not baselines:
        lines += ["", "No baselines were requested."]
        return "\n".join(lines) + "\n"
    lines += [
        "",
        "| Baseline | Baseline head | Upgrade | Previous starts on new schema | Seconds | Detail |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for baseline in baselines:
        starts = baseline["previous_starts_on_new_schema"]
        lines.append(
            f"| {baseline['version']} | `{baseline['baseline_head']}` | {baseline['upgrade']} | "
            f"{'n/a' if starts is None else 'yes' if starts else 'no'} | {baseline['duration_seconds']} | "
            f"{_cell(baseline['detail'])} |"
        )
    return "\n".join(lines) + "\n"


def database_url(admin_url: str, database: str, *, plain: bool = False) -> str:
    """The admin URL pointed at another database; `plain` drops a `+driver` suffix for psycopg."""
    parts = urlsplit(admin_url)
    scheme = parts.scheme.split("+", 1)[0] if plain else parts.scheme
    return urlunsplit((scheme, parts.netloc, f"/{database}", parts.query, parts.fragment))


def runtime_env(base: Mapping[str, str], **extra: str) -> dict[str, str]:
    """A clean child environment: a few inherited basics, the runtime settings and `extra`. No tokens leak in."""
    env = {key: base[key] for key in INHERITED_ENV if key in base}
    env.update(RUNTIME_ENV)
    env.update(extra)
    return env


def log_tail(path: Path, lines: int = LOG_TAIL_LINES) -> str:
    if not path.is_file():
        return ""
    return "\n".join(path.read_text(errors="replace").splitlines()[-lines:])


# Effects


def _run(
    command: Sequence[str | Path],
    *,
    log: Path,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
    timeout: float | None = None,
    what: str,
) -> str:
    """Run a command, append its output to `log`, and return stdout; raise with the log tail on failure."""
    log.parent.mkdir(parents=True, exist_ok=True)
    args = [str(part) for part in command]
    with log.open("a") as stream:
        stream.write(f"$ {' '.join(args)}\n")
        stream.flush()
        try:
            result = subprocess.run(
                args, env=env, cwd=cwd, stdout=subprocess.PIPE, stderr=stream, text=True, timeout=timeout, check=False
            )
        except subprocess.TimeoutExpired as exc:
            raise RehearsalError(f"{what} timed out after {timeout}s") from exc
        stream.write(result.stdout)
    if result.returncode != 0:
        raise RehearsalError(f"{what} failed (exit {result.returncode}):\n{log_tail(log)}")
    return result.stdout


def download_release(version: str, destination: Path, *, repository: str, log: Path) -> None:
    destination.mkdir(parents=True)
    _run(
        ["gh", "release", "download", f"v{version}", "--repo", repository, "--dir", destination]
        + ["--pattern", "*.whl", "--pattern", REQUIREMENTS, "--pattern", MANIFEST],
        log=log,
        env=dict(os.environ),
        what=f"Downloading v{version}",
    )


def install(release_dir: Path, wheel: Path, venv: Path, *, python_version: str, log: Path) -> None:
    """`uv venv` + `uv pip install -r core-requirements.txt <wheel>` + `uv pip check`, as release-cut.yml does."""
    env = dict(os.environ)
    _run(["uv", "venv", "--python", python_version, venv], log=log, env=env, what="Creating a venv")
    python = venv / "bin" / "python"
    _run(
        ["uv", "pip", "install", "--python", python, "-r", release_dir / REQUIREMENTS, wheel],
        log=log,
        env=env,
        what=f"Installing {wheel.name}",
    )
    _run(["uv", "pip", "check", "--python", python], log=log, env=env, what=f"Checking {wheel.name}")


def core_head(venv: Path, *, work: Path, log: Path) -> str:
    output = _run(
        [venv / "bin" / "python", "-I", "-c", CORE_HEAD],
        log=log,
        env=runtime_env(os.environ, AGENTFLOW_ALLOW_NO_DATABASE="true"),
        cwd=work,
        what="Reading the installed migration head",
    )
    return json.loads(output.strip().splitlines()[-1])["core"]


def set_up_release(
    version: str | None, release_dir: Path, venv: Path, *, python_version: str, work: Path, log: Path
) -> tuple[dict, Installed]:
    manifest, wheel = verify_release_files(release_dir, version=version)
    install(release_dir, wheel, venv, python_version=python_version, log=log)
    return manifest, Installed(manifest["version"], venv, core_head(venv, work=work, log=log))


def recreate_database(tool: Installed, name: str, *, admin_url: str, drop_only: bool, work: Path, log: Path) -> None:
    _run(
        [tool.python, "-I", "-c", RECREATE_DATABASE, name, "drop" if drop_only else "create"],
        log=log,
        env=runtime_env(os.environ, REHEARSAL_ADMIN_URL=database_url(admin_url, "postgres", plain=True)),
        cwd=work,
        what=f"{'Dropping' if drop_only else 'Creating'} database {name}",
    )


def database_revision(tool: Installed, url: str, *, work: Path, log: Path) -> str:
    output = _run(
        [tool.python, "-I", "-c", DATABASE_REVISION],
        log=log,
        env=runtime_env(os.environ, REHEARSAL_DATABASE_URL=url),
        cwd=work,
        what="Reading the database revision",
    )
    return output.strip()


def migrate(release: Installed, tenant: str, *, admin_url: str, work: Path, log: Path, timeout: float) -> None:
    """The deploy-time runner: `agentflow-migrate-tenants` for one tenant (Alembic, catalog sync, registration)."""
    _run(
        [release.command("agentflow-migrate-tenants")],
        log=log,
        env=runtime_env(os.environ, DATABASE_URL=database_url(admin_url, "postgres"), TENANT=tenant),
        cwd=work,
        timeout=timeout,
        what=f"agentflow-migrate-tenants from {release.version}",
    )


def pending_after(candidate: Installed, baseline_head: str, *, work: Path, log: Path) -> list[tuple[str, bool]]:
    output = _run(
        [candidate.python, "-I", "-c", PENDING, baseline_head],
        log=log,
        env=runtime_env(os.environ, AGENTFLOW_ALLOW_NO_DATABASE="true"),
        cwd=work,
        what="Planning the candidate upgrade",
    )
    return [(revision, compatible) for revision, compatible in json.loads(output.strip().splitlines()[-1])]


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _ready(port: int) -> tuple[bool, str]:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/ready", timeout=5) as response:
            body = response.read().decode(errors="replace")
            status = response.status
    except urllib.error.HTTPError as exc:
        body, status = exc.read().decode(errors="replace"), exc.code
    except (OSError, urllib.error.URLError) as exc:
        return False, f"not listening ({exc})"
    try:
        payload = json.loads(body)
    except ValueError:
        payload = {}
    if status == 200 and isinstance(payload, dict) and payload.get("ready") is True:
        return True, "ready"
    reason = (payload.get("reason") or payload.get("code")) if isinstance(payload, dict) else None
    return False, f"HTTP {status}: {reason or body[:200]}"


def start_check(
    baseline: Installed, tenant: str, *, admin_url: str, redis_url: str, work: Path, log: Path, timeout: float
) -> tuple[bool, str]:
    """Start the baseline's `agentflow-serve` on the upgraded database and wait for `/ready` to say ready."""
    port = _free_port()
    env = runtime_env(os.environ, DATABASE_URL=database_url(admin_url, tenant), TENANT=tenant, REDIS_URL=redis_url)
    log.parent.mkdir(parents=True, exist_ok=True)
    command = [str(baseline.command("agentflow-serve")), "--host", "127.0.0.1", "--port", str(port)]
    with log.open("a") as stream:
        stream.write(f"$ {' '.join(command)}\n")
        stream.flush()
        process = subprocess.Popen(
            command,
            env=env,
            cwd=work,
            stdout=stream,
            stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.monotonic() + timeout
            last = "not started"
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    return False, f"agentflow-serve exited ({process.returncode}) before ready:\n{log_tail(log)}"
                ready, last = _ready(port)
                if ready:
                    return True, f"agentflow-serve {baseline.version} reported /ready on the upgraded schema"
                time.sleep(1)
            return False, f"agentflow-serve {baseline.version} not ready after {timeout:.0f}s; last /ready: {last}"
        finally:
            process.terminate()
            try:
                process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def rehearse_baseline(
    version: str,
    index: int,
    candidate: Installed,
    *,
    args: argparse.Namespace,
    work: Path,
    logs: Path,
) -> dict[str, object]:
    """Rehearse one baseline and return its evidence; errors become a failed upgrade with the reason."""
    started = time.monotonic()
    evidence: dict[str, object] = {
        "version": version,
        "baseline_head": None,
        "candidate_head": candidate.head,
        "upgrade": "failed",
        "previous_starts_on_new_schema": None,
        "applied_revisions": [],
        "backward_incompatible_revisions": [],
        "detail": "",
        "duration_seconds": 0.0,
    }
    tenant = f"rehearsal_{index}"
    log = logs / f"{version}.log"
    stage = "download"
    created = False
    try:
        release_dir = work / f"baseline-{version}"
        download_release(version, release_dir, repository=args.repository, log=log)
        stage = "install"
        _, baseline = set_up_release(
            version, release_dir, work / f"venv-{version}", python_version=args.python, work=work, log=log
        )
        evidence["baseline_head"] = baseline.head
        stage = "baseline migration"
        recreate_database(candidate, tenant, admin_url=args.admin_database_url, drop_only=False, work=work, log=log)
        created = True
        migrate(baseline, tenant, admin_url=args.admin_database_url, work=work, log=log, timeout=args.step_timeout)
        tenant_url = database_url(args.admin_database_url, tenant, plain=True)
        at = database_revision(candidate, tenant_url, work=work, log=log)
        if at != baseline.head:
            raise RehearsalError(f"after the baseline migration the database is at {at!r}, not {baseline.head!r}")
        stage = "upgrade plan"
        pending = pending_after(candidate, baseline.head, work=work, log=log)
        evidence["applied_revisions"] = [revision for revision, _ in pending]
        evidence["backward_incompatible_revisions"] = [revision for revision, ok in pending if not ok]
        stage = "candidate upgrade"
        migrate(candidate, tenant, admin_url=args.admin_database_url, work=work, log=log, timeout=args.step_timeout)
        at = database_revision(candidate, tenant_url, work=work, log=log)
        if at != candidate.head:
            raise RehearsalError(f"after the candidate upgrade the database is at {at!r}, not {candidate.head!r}")
        evidence["upgrade"] = "passed"
        stage = "start check"
        if baseline.head == candidate.head:
            starts, reason = True, "same migration head; the upgrade applied no revisions"
        else:
            starts, reason = start_check(
                baseline,
                tenant,
                admin_url=args.admin_database_url,
                redis_url=args.redis_url,
                work=work,
                log=log,
                timeout=args.start_timeout,
            )
        evidence["previous_starts_on_new_schema"] = starts
        incompatible = evidence["backward_incompatible_revisions"]
        evidence["detail"] = reason + (f"; declared backward_compatible=False: {incompatible}" if incompatible else "")
    except (RehearsalError, OSError, ValueError, KeyError) as exc:
        evidence["detail"] = f"{stage}: {exc}"
    finally:
        if created and not args.keep_databases:
            try:
                recreate_database(
                    candidate, tenant, admin_url=args.admin_database_url, drop_only=True, work=work, log=log
                )
            except RehearsalError as exc:
                print(f"warning: could not drop {tenant}: {exc}", file=sys.stderr)
        evidence["duration_seconds"] = round(time.monotonic() - started, 1)
    return evidence


def write_outputs(report: Mapping, output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2) + "\n")
    summary = render_summary(report)
    print(summary)
    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        with open(step_summary, "a") as stream:
            stream.write(summary + "\n")


def rehearse(args: argparse.Namespace, work: Path) -> dict[str, object]:
    logs = args.log_dir.resolve() if args.log_dir else work / "logs"
    candidate_dir = args.candidate_dir.resolve()
    candidate_info: dict[str, object] = {"version": None, "head": None}
    try:
        manifest, candidate = set_up_release(
            None,
            candidate_dir,
            work / "venv-candidate",
            python_version=args.python,
            work=work,
            log=logs / "candidate.log",
        )
    except (RehearsalError, OSError, ValueError, KeyError) as exc:
        candidate_info["error"] = f"candidate setup: {exc}"
        report = build_report(candidate_info, [])
        report["result"] = "failed"
        return report
    candidate_info.update(version=candidate.version, head=candidate.head, source_sha=manifest.get("source_sha"))
    try:
        baselines = dedupe_baselines(args.baseline, candidate_version=candidate.version)
    except RehearsalError as exc:
        candidate_info["error"] = str(exc)
        report = build_report(candidate_info, [])
        report["result"] = "failed"
        return report
    evidence = [
        rehearse_baseline(version, index, candidate, args=args, work=work, logs=logs)
        for index, version in enumerate(baselines, start=1)
    ]
    return build_report(candidate_info, evidence)


def default_python() -> str:
    return (REPOSITORY / ".python-version").read_text().strip()


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--candidate-dir", type=Path, required=True, help="built wheel, requirements and manifest")
    parser.add_argument("--baseline", action="append", default=[], help="published version to upgrade from")
    parser.add_argument("--admin-database-url", required=True, help="PostgreSQL URL of the admin database")
    parser.add_argument("--redis-url", default="redis://localhost:6379/0", help="Redis for the baseline start check")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--repository", default=RELEASE_REPOSITORY)
    parser.add_argument("--python", default=None, help="Python for the venvs (default: .python-version)")
    parser.add_argument("--work-dir", type=Path, help="keep venvs and downloads here instead of a temporary dir")
    parser.add_argument("--log-dir", type=Path, help="keep per-baseline logs here")
    parser.add_argument("--step-timeout", type=float, default=1800.0, help="seconds per migration run")
    parser.add_argument("--start-timeout", type=float, default=180.0, help="seconds to wait for /ready")
    parser.add_argument("--keep-databases", action="store_true", help="leave the rehearsal databases in place")
    args = parser.parse_args(argv)
    args.python = args.python or default_python()
    dedupe_baselines(args.baseline)
    if shutil.which("uv") is None:
        parser.error("uv must be on PATH")
    if args.baseline and shutil.which("gh") is None:
        parser.error("gh must be on PATH to download baselines")
    return args


def main(argv: Sequence[str] | None = None) -> int:
    try:
        args = parse_args(argv)
    except RehearsalError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.work_dir:
        work = args.work_dir.resolve()
        work.mkdir(parents=True, exist_ok=True)
        if any(work.iterdir()):
            print(f"error: --work-dir {work} must be empty", file=sys.stderr)
            return 2
        report = rehearse(args, work)
    else:
        with tempfile.TemporaryDirectory(prefix="agentflow-rehearsal-") as temporary:
            report = rehearse(args, Path(temporary))
    write_outputs(report, args.output)
    return 0 if report["result"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
