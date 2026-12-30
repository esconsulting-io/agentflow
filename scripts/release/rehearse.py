"""Rehearse the candidate's migrations from each published baseline before the release is tagged.

For every baseline the rehearsal downloads the published release, checks its bytes against its `core-release.json`,
installs it and the candidate into separate clean environments outside the checkout, and migrates a fresh disposable
database to the baseline's head with the baseline's own `agentflow-migrate-tenants`. It then starts the baseline's
`agentflow-serve` and populates the tenant through that version's own API (`populate.py`: users, agents,
conversations with chat turns, memories, MCP servers, a skill, wiki pages, settings, a question set, budget rows and,
with object storage, a knowledge base with ingested files and an attachment), and counts the rows of every table.
It upgrades that populated database with the candidate's `agentflow-migrate-tenants`, counts again, starts the
candidate's server and reads every seeded object back through its API, and finally starts the baseline's
`agentflow-serve` on the upgraded database to see whether the previous version still becomes ready (`/ready`).

A failed upgrade fails the rehearsal (the JSON is still written first), and so does seeded data the candidate cannot
read back after the upgrade, or a baseline whose own API cannot be populated. A baseline that cannot start on the new
schema, an applied revision that declares `backward_compatible = False`, or a table that lost rows only marks the cut
migration-risky.

Usage (the release cut runs this after building the candidate, with Postgres and Redis service containers):

    python -m scripts.release.rehearse --candidate-dir dist/release --baseline 0.3.0a214 [--baseline ...] \\
        --admin-database-url postgresql://postgres:postgres@localhost:5432/postgres \\
        --redis-url redis://localhost:6379/0 [--s3-endpoint-url http://127.0.0.1:4566] --output dist/rehearsal.json

Baselines released before Core moved repository are in `release-history/legacy-releases.json`: each is downloaded
from the repository its entry names (then from `--repository`, for runs before that repository got its name), and
every downloaded asset must match the sha256 the ledger recorded. GH_TOKEN must be able to read every repository the
ledger names (`esconsulting-io/agentflow-legacy` and `esconsulting-io/agentflow-interim`) and this one.

Only the standard library is used: the script runs with the runner's plain `python`. It needs `uv` and an
authenticated `gh` (GH_TOKEN) on PATH, and this checkout (for `tests/stack_e2e/fake_llm_provider.py`, the scripted
model the seeded chat turns and knowledge-base embeddings use; nothing leaves the host). Without `--s3-endpoint-url`
the knowledge base and attachment are not seeded and the report says so.
"""

import argparse
from collections.abc import Iterable, Iterator, Mapping, Sequence
import contextlib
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
import uuid

from scripts.release import populate
from scripts.release.next_version import parse_release

REPOSITORY = Path(__file__).resolve().parents[2]
RELEASE_REPOSITORY = "esconsulting-io/agentflow"
LEDGER = REPOSITORY / "release-history" / "legacy-releases.json"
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
# Rows per table in the tenant database, to compare before and after the upgrade.
TABLE_COUNTS = (
    "import json, os, psycopg\n"
    "from psycopg import sql\n"
    "with psycopg.connect(os.environ['REHEARSAL_DATABASE_URL']) as conn:\n"
    "    tables = [row[0] for row in conn.execute(\n"
    "        \"SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename\")]\n"
    "    count = sql.SQL('SELECT count(*) FROM {}')\n"
    "    print(json.dumps({t: conn.execute(count.format(sql.Identifier(t))).fetchone()[0] for t in tables}))\n"
)
# Run by the baseline's interpreter: a KB row made by that release's own model, for releases whose create route fails.
CREATE_KB_ROW = (
    "import asyncio, os, sys\n"
    "from config.settings import DEFAULT_EMBEDDING_MODEL\n"
    "from framework.knowledge.kb_config import KnowledgeBaseSettings\n"
    "from framework.knowledge.knowledge_base import KnowledgeBase\n"
    "from framework.database.connection import close_database, tenant_context\n"
    "async def main():\n"
    "    async with tenant_context(os.environ['TENANT']):\n"
    "        config = {'embedding_model': DEFAULT_EMBEDDING_MODEL}\n"
    "        settings = KnowledgeBaseSettings.model_validate(config, strict=False)\n"
    "        kb = KnowledgeBase(sys.argv[1], 'Seeded by the migration rehearsal', tenant=os.environ['TENANT'],\n"
    "                           settings=settings, is_public=True)\n"
    "        print(await kb.save_to_database())\n"
    "    await close_database()\n"
    "asyncio.run(main())\n"
)
# Runs inside the baseline release, so it must import S3Service from wherever that release keeps it:
# framework.storage since 0.11.0rc1, framework.services before.
ENSURE_BUCKET = (
    "import asyncio, os\n"
    "try:\n"
    "    from framework.storage.s3_service import S3Service\n"
    "except ImportError:\n"
    "    from framework.services.s3_service import S3Service\n"
    "asyncio.run(S3Service(os.environ['TENANT']).ensure_bucket_provisioned())\n"
)
# Fixed, development-only key for the seeded tenant's encrypted columns (the stack e2e uses the same).
REHEARSAL_ENCRYPTION_KEY = "0123456789abcdef" * 4  # pragma: allowlist secret
FAKE_PROVIDER_DIR = REPOSITORY / "tests" / "stack_e2e"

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


def add_reference_pin(baselines: Sequence[str], pin: str | None, *, candidate_version: str) -> list[str]:
    """Add the reference deployment's pin, unless that deployment already runs the candidate or something newer.

    An rc soaks while the deployment moves on to later builds, so at promotion its pin is often newer than the
    candidate. Nobody upgrades from a newer version, and a newer schema makes the candidate's upgrade plan fail.
    """
    pin = (pin or "").strip()
    if not pin:
        return list(baselines)
    pinned, candidate = parse_release(f"v{pin}"), parse_release(f"v{candidate_version}")
    if pinned is None or candidate is None:
        raise RehearsalError(f"Cannot compare the reference pin {pin!r} with the candidate {candidate_version!r}")
    if pinned >= candidate:
        print(f"Reference pin {pin} is not older than the candidate {candidate_version}: no upgrade to rehearse")
        return list(baselines)
    return dedupe_baselines([*baselines, pin], candidate_version=candidate_version)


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
    """Fail on a failed upgrade or lost seeded data; mark risky when a baseline cannot run on the upgraded schema,
    applies a revision declared not backward compatible, or leaves a table with fewer rows."""
    failed = any(baseline["upgrade"] != "passed" or baseline.get("data_check") == "failed" for baseline in baselines)
    risky = any(
        baseline["upgrade"] == "passed"
        and (
            baseline["previous_starts_on_new_schema"] is not True
            or baseline["backward_incompatible_revisions"]
            or (baseline.get("row_changes") or {}).get("tables_with_fewer_rows")
        )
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
        "| Baseline | Baseline head | Seeded through its API | Upgrade | Seeded data after upgrade "
        "| Previous starts on new schema | Seconds | Detail |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for baseline in baselines:
        starts = baseline["previous_starts_on_new_schema"]
        seeded = baseline.get("seeded")
        lines.append(
            f"| {baseline['version']} | `{baseline['baseline_head']}` | "
            f"{populate.summarize(seeded) if seeded else 'nothing (empty database)'} | {baseline['upgrade']} | "
            f"{baseline.get('data_check', 'not-run')} | "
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


@dataclass(frozen=True)
class Ledger:
    """The release ledger: the repository each release from before a move lives in, and its asset digests."""

    repositories: Mapping[str, str]
    digests: Mapping[str, Mapping[str, str]]

    def sources(self, version: str, repository: str) -> list[str]:
        """Repositories to download `version` from, in order: the ledger's repository for it, then `repository`.

        Before a move the ledger already names the repository by its future name, which does not exist yet (a 404
        there means "not here"), and the release is still in `repository`."""
        recorded = self.repositories.get(version)
        if recorded and recorded != repository:
            return [recorded, repository]
        return [repository]


def load_ledger(path: Path) -> Ledger:
    if not path.exists():
        return Ledger({}, {})
    document = json.loads(path.read_text())
    repositories: dict[str, str] = {}
    digests: dict[str, dict[str, str]] = {}
    for entry in document.get("releases", []):
        tag, assets, repository = entry.get("tag"), entry.get("assets"), entry.get("repository")
        if not isinstance(tag, str) or not tag.startswith("v") or not VERSION.fullmatch(tag[1:]):
            raise RehearsalError(f"{path} lists {tag!r}, which is not a release tag")
        if not isinstance(repository, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
            raise RehearsalError(f"{path} must name the repository of {tag} as owner/name")
        if not isinstance(assets, dict) or not all(
            isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest) for digest in assets.values()
        ):
            raise RehearsalError(f"{path} must give each asset of {tag} a sha256 digest")
        repositories[tag[1:]] = repository
        digests[tag[1:]] = dict(assets)
    return Ledger(repositories, digests)


def verify_ledger_digests(directory: Path, expected: Mapping[str, str], *, version: str) -> None:
    """A legacy baseline's downloaded assets are exactly the ones the ledger recorded, byte for byte."""
    present = sorted(path.name for path in directory.iterdir() if path.is_file())
    if present != sorted(expected):
        raise RehearsalError(f"v{version} assets {present} differ from the ledger's {sorted(expected)}")
    for name, digest in expected.items():
        actual = hashlib.sha256((directory / name).read_bytes()).hexdigest()
        if actual != digest:
            raise RehearsalError(f"v{version} {name} has sha256 {actual}, the ledger recorded {digest}")


def download_release(
    version: str,
    destination: Path,
    *,
    repositories: Sequence[str],
    log: Path,
    digests: Mapping[str, str] | None = None,
) -> None:
    """Fetch all assets from the first repository that has the release: RC manifests also bind the source archive and
    rehearsal evidence. A legacy baseline must then match the ledger's digests."""
    if not repositories:
        raise RehearsalError(f"no repository to download v{version} from")
    for index, repository in enumerate(repositories):
        shutil.rmtree(destination, ignore_errors=True)
        destination.mkdir(parents=True)
        try:
            _run(
                ["gh", "release", "download", f"v{version}", "--repo", repository, "--dir", destination],
                log=log,
                env=dict(os.environ),
                what=f"Downloading v{version} from {repository}",
            )
        except RehearsalError:
            if index == len(repositories) - 1:
                raise
            continue
        break
    if digests is not None:
        verify_ledger_digests(destination, digests, version=version)


def install(release_dir: Path, wheel: Path, venv: Path, *, python_version: str, log: Path) -> None:
    """`uv venv` + `uv pip install -r core-requirements.txt <wheel>` + `uv pip check`, as release-cut.yml does.

    Each release installs exactly as published: `UV_NO_CONFIG` keeps this checkout's `[tool.uv]` settings (such as
    `constraint-dependencies` raised for a CVE after an older release was cut) out of its resolution.
    """
    env = dict(os.environ, UV_NO_CONFIG="1")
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


@contextlib.contextmanager
def serve(release: Installed, env: Mapping[str, str], *, work: Path, log: Path, timeout: float) -> Iterator[str]:
    """Run `release`'s `agentflow-serve` until `/ready`; yield its base URL, then stop it.

    Raises RehearsalError when it exits or is not ready within `timeout`.
    """
    port = _free_port()
    log.parent.mkdir(parents=True, exist_ok=True)
    command = [str(release.command("agentflow-serve")), "--host", "127.0.0.1", "--port", str(port)]
    with log.open("a") as stream:
        stream.write(f"$ {' '.join(command)}\n")
        stream.flush()
        process = subprocess.Popen(command, env=dict(env), cwd=work, stdout=stream, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + timeout
            last = "not started"
            while True:
                if process.poll() is not None:
                    raise RehearsalError(
                        f"agentflow-serve {release.version} exited ({process.returncode}) before ready:\n"
                        + log_tail(log)
                    )
                ready, last = _ready(port)
                if ready:
                    break
                if time.monotonic() >= deadline:
                    raise RehearsalError(
                        f"agentflow-serve {release.version} not ready after {timeout:.0f}s; last /ready: {last}"
                    )
                time.sleep(1)
            yield f"http://127.0.0.1:{port}"
        finally:
            process.terminate()
            try:
                process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def start_check(
    baseline: Installed, tenant: str, *, admin_url: str, redis_url: str, work: Path, log: Path, timeout: float
) -> tuple[bool, str]:
    """Start the baseline's `agentflow-serve` on the upgraded database and wait for `/ready` to say ready."""
    env = runtime_env(os.environ, DATABASE_URL=database_url(admin_url, tenant), TENANT=tenant, REDIS_URL=redis_url)
    try:
        with serve(baseline, env, work=work, log=log, timeout=timeout):
            return True, f"agentflow-serve {baseline.version} reported /ready on the upgraded schema"
    except RehearsalError as exc:
        return False, str(exc)


def seed_env(
    tenant: str, *, admin_url: str, redis_url: str, provider_url: str, s3_endpoint_url: str | None
) -> dict[str, str]:
    """A dev-bypass server for one tenant whose only model provider is the local scripted one."""
    extra = {
        "DATABASE_URL": database_url(admin_url, tenant),
        "TENANT": tenant,
        "TENANT_NAMES": tenant,
        "DEV_TENANT_NAME": tenant,
        "REDIS_URL": redis_url,
        "LOCAL_DEVELOPMENT": "true",
        "DEV_AUTH_BYPASS": "true",
        "WORKER_MODE": "both",
        "ENCRYPTION_KEY": REHEARSAL_ENCRYPTION_KEY,
        "ANTHROPIC_API_KEY": "rehearsal-fake-anthropic",
        "ANTHROPIC_API_BASE": provider_url,
        "OPENAI_API_KEY": "rehearsal-fake-openai",
        "OPENAI_BASE_URL": f"{provider_url}/v1",
        "AWS_EC2_METADATA_DISABLED": "true",
    }
    if s3_endpoint_url:
        extra.update(
            S3_ENDPOINT_URL=s3_endpoint_url,
            S3_ALLOW_UNHARDENED_LOCAL_ENDPOINT="true",
            S3_UNHARDENED_LOCAL_ENDPOINT_HOSTS=urlsplit(s3_endpoint_url).hostname or "",
            AWS_ACCESS_KEY_ID="test",
            AWS_SECRET_ACCESS_KEY="test",  # pragma: allowlist secret
            AWS_REGION="us-east-1",
        )
    return runtime_env(os.environ, **extra)


@contextlib.contextmanager
def fake_provider(candidate: Installed, *, work: Path, log: Path) -> Iterator[str]:
    """The stack e2e's scripted LLM provider (Anthropic messages, OpenAI embeddings), run by the candidate's Python."""
    port = _free_port()
    command = [
        str(candidate.python), "-m", "uvicorn", "--app-dir", str(FAKE_PROVIDER_DIR),
        "fake_llm_provider:app", "--host", "127.0.0.1", "--port", str(port),
    ]  # fmt: skip
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a") as stream:
        process = subprocess.Popen(
            command, env=runtime_env(os.environ), cwd=work, stdout=stream, stderr=subprocess.STDOUT
        )
        try:
            deadline = time.monotonic() + 60
            while True:
                if process.poll() is not None:
                    raise RehearsalError(f"the scripted provider exited ({process.returncode}):\n{log_tail(log)}")
                with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", port), timeout=1):
                    break
                if time.monotonic() >= deadline:
                    raise RehearsalError("the scripted provider did not listen within 60s")
                time.sleep(0.5)
            yield f"http://127.0.0.1:{port}"
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def table_counts(tool: Installed, url: str, *, work: Path, log: Path) -> dict[str, int]:
    output = _run(
        [tool.python, "-I", "-c", TABLE_COUNTS],
        log=log,
        env=runtime_env(os.environ, REHEARSAL_DATABASE_URL=url),
        cwd=work,
        what="Counting rows",
    )
    return json.loads(output.strip().splitlines()[-1])


def compare_counts(before: Mapping[str, int], after: Mapping[str, int]) -> dict[str, object]:
    """Tables that lost rows, and tables the upgrade dropped (with the rows they held)."""
    shrunk = {
        table: [count, after[table]] for table, count in before.items() if table in after and after[table] < count
    }
    dropped = {table: count for table, count in before.items() if table not in after}
    return {"tables_with_fewer_rows": shrunk, "dropped_tables": dropped}


def populate_baseline(
    baseline: Installed, tenant: str, *, env: Mapping[str, str], storage: bool, work: Path, log: Path, timeout: float
) -> dict[str, object]:
    """Seed the tenant through the baseline's own server; returns the manifest `populate.verify` reads back."""
    if storage:
        _run(
            [baseline.python, "-I", "-c", ENSURE_BUCKET], log=log, env=env, cwd=work, what="Creating the tenant bucket"
        )

    def create_kb_row(name: str) -> str:
        output = _run(
            [baseline.python, "-I", "-c", CREATE_KB_ROW, name], log=log, env=env, cwd=work, what="Creating the KB row"
        )
        return output.strip().splitlines()[-1]

    with serve(baseline, env, work=work, log=log, timeout=timeout) as url:
        try:
            return populate.seed(populate.Api(url, tenant), storage=storage, create_kb_row=create_kb_row)
        except populate.PopulateError as exc:
            raise RehearsalError(str(exc)) from exc


def verify_candidate(
    candidate: Installed,
    tenant: str,
    manifest: Mapping,
    *,
    env: Mapping[str, str],
    work: Path,
    log: Path,
    timeout: float,
) -> list[str]:
    with serve(candidate, env, work=work, log=log, timeout=timeout) as url:
        return populate.verify(populate.Api(url, tenant), manifest)


def rehearse_baseline(
    version: str,
    index: int,
    candidate: Installed,
    *,
    args: argparse.Namespace,
    work: Path,
    logs: Path,
    download_error: Exception | None,
    provider_url: str | None = None,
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
        "seeded": None,
        "data_check": "not-run",
        "data_problems": [],
        "row_changes": None,
        "detail": "",
        "duration_seconds": 0.0,
    }
    # Unique per run: the tenant's budget state lives in Redis too, and a reused name meets an earlier run's state.
    tenant = f"rehearsal_{args.run_id}_{index}"
    log = logs / f"{version}.log"
    stage = "download"
    created = False
    try:
        if download_error is not None:
            raise download_error
        release_dir = work / f"baseline-{version}"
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
        before = None
        if provider_url is not None:
            stage = "populating through the baseline's API"
            env = seed_env(
                tenant,
                admin_url=args.admin_database_url,
                redis_url=args.redis_url,
                provider_url=provider_url,
                s3_endpoint_url=args.s3_endpoint_url,
            )
            manifest = populate_baseline(
                baseline,
                tenant,
                env=env,
                storage=bool(args.s3_endpoint_url),
                work=work,
                log=log,
                timeout=args.start_timeout,
            )
            evidence["seeded"] = manifest["counts"]
            before = table_counts(candidate, tenant_url, work=work, log=log)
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
        if before is not None:
            stage = "data check"
            evidence["row_changes"] = compare_counts(before, table_counts(candidate, tenant_url, work=work, log=log))
            problems = verify_candidate(
                candidate, tenant, manifest, env=env, work=work, log=log, timeout=args.start_timeout
            )
            evidence["data_problems"] = problems
            evidence["data_check"] = "failed" if problems else "passed"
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
        if evidence["data_problems"]:
            evidence["detail"] += f"; seeded data missing after the upgrade: {evidence['data_problems']}"
        shrunk = (evidence["row_changes"] or {}).get("tables_with_fewer_rows")
        if shrunk:
            evidence["detail"] += f"; tables with fewer rows after the upgrade: {shrunk}"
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
        baselines = add_reference_pin(
            dedupe_baselines(args.baseline, candidate_version=candidate.version),
            args.reference_pin,
            candidate_version=candidate.version,
        )
    except RehearsalError as exc:
        candidate_info["error"] = str(exc)
        report = build_report(candidate_info, [])
        report["result"] = "failed"
        return report
    candidate_info["populated"] = args.populate
    # Stage immutable dependencies before slow database rehearsals can outlive API availability.
    download_errors: dict[str, Exception] = {}
    for version in baselines:
        try:
            ledger = load_ledger(args.ledger)
            download_release(
                version,
                work / f"baseline-{version}",
                repositories=ledger.sources(version, args.repository),
                digests=ledger.digests.get(version),
                log=logs / f"{version}.log",
            )
        except (RehearsalError, OSError, ValueError, KeyError) as exc:
            download_errors[version] = exc
    with contextlib.ExitStack() as stack:
        provider_url = None
        if args.populate and baselines:
            try:
                provider_url = stack.enter_context(fake_provider(candidate, work=work, log=logs / "provider.log"))
            except RehearsalError as exc:
                candidate_info["error"] = f"scripted provider: {exc}"
                report = build_report(candidate_info, [])
                report["result"] = "failed"
                return report
        evidence = [
            rehearse_baseline(
                version,
                index,
                candidate,
                args=args,
                work=work,
                logs=logs,
                download_error=download_errors.get(version),
                provider_url=provider_url,
            )
            for index, version in enumerate(baselines, start=1)
        ]
    return build_report(candidate_info, evidence)


def default_python() -> str:
    return (REPOSITORY / ".python-version").read_text().strip()


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--candidate-dir", type=Path, required=True, help="built wheel, requirements and manifest")
    parser.add_argument("--baseline", action="append", default=[], help="published version to upgrade from")
    parser.add_argument(
        "--reference-pin", help="version the reference deployment runs; a baseline only when older than the candidate"
    )
    parser.add_argument("--admin-database-url", required=True, help="PostgreSQL URL of the admin database")
    parser.add_argument("--redis-url", default="redis://localhost:6379/0", help="Redis for the baseline start check")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--repository", default=RELEASE_REPOSITORY, help="where releases cut after the move live")
    parser.add_argument("--ledger", type=Path, default=LEDGER, help="legacy release ledger (pre-move releases)")
    parser.add_argument("--python", default=None, help="Python for the venvs (default: .python-version)")
    parser.add_argument("--work-dir", type=Path, help="keep venvs and downloads here instead of a temporary dir")
    parser.add_argument("--log-dir", type=Path, help="keep per-baseline logs here")
    parser.add_argument("--step-timeout", type=float, default=1800.0, help="seconds per migration run")
    parser.add_argument("--start-timeout", type=float, default=180.0, help="seconds to wait for /ready")
    parser.add_argument("--keep-databases", action="store_true", help="leave the rehearsal databases in place")
    parser.add_argument(
        "--s3-endpoint-url", help="S3-compatible storage (LocalStack) for the seeded knowledge base and attachment"
    )
    parser.add_argument(
        "--no-populate",
        dest="populate",
        action="store_false",
        help="upgrade an empty database (no seeding through the baseline's API, no data check)",
    )
    args = parser.parse_args(argv)
    args.python = args.python or default_python()
    args.run_id = uuid.uuid4().hex[:8]
    dedupe_baselines(args.baseline)
    if shutil.which("uv") is None:
        parser.error("uv must be on PATH")
    if (args.baseline or args.reference_pin) and shutil.which("gh") is None:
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
