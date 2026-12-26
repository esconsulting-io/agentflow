"""Start one persistent local installation with no external identity provider.

Customer extensions and bundled content packs stay off unless ``.env.local`` opts in with
``AGENTFLOW_EXTENSION_MODULES`` or ``AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED``; the shell's values are never inherited.
"""

from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import secrets
import subprocess
import sys

from dotenv import dotenv_values

from agentflow_core.database.tenant_names import excluded_tenant_database_names, normalize_tenant_name

ROOT = Path(__file__).resolve().parent.parent
# compose.local-s3.yml starts the local file storage with these.
LOCAL_S3_KEY = "agentflow-local"
S3_ENDPOINT_SETTINGS = ("S3_ENDPOINT_URL", "AWS_ENDPOINT_URL_S3")
# Settings a hosted shell may carry that would load code into the local API. Only `.env.local` can set them here.
LOCAL_OPT_IN_DEFAULTS = {"AGENTFLOW_EXTENSION_MODULES": "", "AGENTFLOW_BUNDLED_CONTENT_PACKS_ENABLED": "false"}


def require_valid_port(port: str) -> None:
    if not port.isdecimal() or not 1024 <= int(port) <= 65535:
        raise ValueError(
            "Local ports must be integers between 1024 and 65535. "
            "Check the AGENTFLOW_LOCAL_*_PORT settings in .env.local."
        )


def local_environment() -> dict[str, str]:
    """Keep the encryption key across restarts; isolate local identity and storage from hosted configuration."""
    path = ROOT / ".env.local"
    if not path.exists():
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
            stream.write(
                "# Local-only secrets. Add OPENAI_API_KEY, ANTHROPIC_API_KEY, or OPENROUTER_API_KEY here.\n"
                f"ENCRYPTION_KEY={secrets.token_hex(32)}\n"
            )
    values = {key: value for key, value in dotenv_values(path).items() if value is not None}
    if not values.get("ENCRYPTION_KEY"):
        values["ENCRYPTION_KEY"] = secrets.token_hex(32)
        with path.open("a") as stream:
            stream.write(f"\nENCRYPTION_KEY={values['ENCRYPTION_KEY']}\n")
    path.chmod(0o600)
    env = {**os.environ, **values}
    tenant = os.environ.get("AGENTFLOW_LOCAL_TENANT", values.get("AGENTFLOW_LOCAL_TENANT", "agentflow"))
    if not tenant or normalize_tenant_name(tenant) != tenant or tenant in excluded_tenant_database_names(env):
        raise ValueError("Choose a lowercase, non-reserved local tenant name")
    postgres_port = env.get("AGENTFLOW_LOCAL_POSTGRES_PORT", "15432")
    redis_port = env.get("AGENTFLOW_LOCAL_REDIS_PORT", "16379")
    s3_port = env.get("AGENTFLOW_LOCAL_S3_PORT", "14566")
    for port in (postgres_port, redis_port, s3_port, env.get("AGENTFLOW_LOCAL_API_PORT", "8001")):
        require_valid_port(port)
    env.update(
        ENVIRONMENT="development",
        LOCAL_DEVELOPMENT="true",
        DEV_AUTH_BYPASS="true",
        AGENTFLOW_LOCAL_TENANT=tenant,
        DEV_TENANT_NAME=tenant,
        TENANT=tenant,
        TENANT_NAMES=tenant,
        PREWARM_TENANTS=tenant,
        DATABASE_URL=f"postgresql://postgres:postgres@127.0.0.1:{postgres_port}/{tenant}",
        REDIS_URL=f"redis://127.0.0.1:{redis_port}/0",
        AGENTFLOW_TENANT_ROUTING_MODE="configured",
        PLATFORM_LLM_API_KEY_SOURCE="environment",
        DD_TRACE_ENABLED="false",
        DD_LLMOBS_ENABLED="false",
        WORKER_MODE="both",
    )
    env.update({key: values.get(key, default) for key, default in LOCAL_OPT_IN_DEFAULTS.items()})
    if not any(name in values for name in S3_ENDPOINT_SETTINGS):
        # A key pair for S3 alone, so AWS credentials for Bedrock stay usable and never sign local storage requests.
        env.update(
            S3_ENDPOINT_URL=f"http://127.0.0.1:{s3_port}",
            S3_ACCESS_KEY_ID=LOCAL_S3_KEY,
            S3_SECRET_ACCESS_KEY=LOCAL_S3_KEY,
            S3_ALLOW_UNHARDENED_LOCAL_ENDPOINT="true",
        )
    return env


def uses_local_s3(env: dict[str, str]) -> bool:
    """Whether this start runs its own file storage, rather than an endpoint that `.env.local` names."""
    return env.get("S3_ACCESS_KEY_ID") == LOCAL_S3_KEY


def compose_command(env: dict[str, str]) -> list[str]:
    """Compose invocation for this checkout's own storage project."""
    project = "agentflow-local-" + hashlib.sha256(str(ROOT).encode()).hexdigest()[:8]
    tenant = env["TENANT"]
    if tenant != "agentflow":
        project += f"-{tenant}"
    files = ["--project-directory", str(ROOT), "-f", str(ROOT / "docker/compose.local.yml")]
    if uses_local_s3(env):
        files += ["-f", str(ROOT / "docker/compose.local-s3.yml")]
    return ["docker", "compose", "-p", project, *files]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("start", "stop"), nargs="?", default="start")
    args = parser.parse_args()
    try:
        env = local_environment()
    except ValueError as error:
        parser.error(str(error))
    compose = compose_command(env)
    if args.action == "stop":
        subprocess.run([*compose, "down"], cwd=ROOT, env=env, check=True)
        return
    subprocess.run([*compose, "up", "-d", "--wait"], cwd=ROOT, env=env, check=True)
    subprocess.run([sys.executable, "agentflow_core/scripts/migrate_tenants.py"], cwd=ROOT, env=env, check=True)
    if uses_local_s3(env):
        subprocess.run(
            [sys.executable, "-m", "agentflow_core.scripts.create_tenant_bucket"], cwd=ROOT, env=env, check=True
        )
    port = env.get("AGENTFLOW_LOCAL_API_PORT", "8001")
    print(f"Local Core: http://127.0.0.1:{port} (tenant {env['TENANT']}, no sign-in)", flush=True)
    if env["AGENTFLOW_EXTENSION_MODULES"]:
        print(f"Extensions from .env.local: {env['AGENTFLOW_EXTENSION_MODULES']}", flush=True)
    print(f"Ctrl-C stops the API; `make local-stop TENANT={env['TENANT']}` stops storage.", flush=True)
    os.chdir(ROOT)
    os.execve(
        sys.executable,
        [
            sys.executable,
            "-m",
            "uvicorn",
            "agentflow_core.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            port,
            "--log-config",
            "agentflow_core/config/uvicorn_logging.json",
        ],
        env,
    )


if __name__ == "__main__":
    main()
