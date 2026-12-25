import asyncio
from dataclasses import asdict
from hashlib import sha256
import inspect
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from agentflow_core.mcp import token_refresh
from tests.fixtures.oauth_refresh_ownership import observe_refresh_transaction_ownership

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]
_MODEL = Path(__file__).resolve().parents[2] / "verification/oauth_refresh"
_TLC_SHA256 = json.loads((Path(__file__).resolve().parents[2] / "verification/tlc.json").read_text())["sha256"]


@pytest.mark.parametrize("historical", [False, True])
async def test_oauth_refresh_ownership_model(processing_tenant, monkeypatch, tmp_path, historical):
    refresh = token_refresh.refresh_oauth_credential
    if historical:
        namespace = dict(vars(token_refresh))
        exec(
            compile(
                (_MODEL / "refresh_without_transaction_lock.fixture").read_text(),
                "refresh_without_transaction_lock.fixture",
                "exec",
            ),
            namespace,
        )
        historical_refresh = namespace["_perform_refresh"]
        skew_seconds = inspect.signature(refresh).parameters["skew_seconds"].default

        # The public entry point, running the counterexample core in place of the current one.
        async def refresh_with_historical_core(*, server, credential, reason, session=None, http=None):
            return await historical_refresh(
                server=server,
                credential=credential,
                reason=reason,
                skew_seconds=skew_seconds,
                session=session,
                http=http,
            )

        refresh = refresh_with_historical_core

    observed = await observe_refresh_transaction_ownership(monkeypatch, refresh, tmp_path)
    directory = Path(os.environ.get("OAUTH_REFRESH_MODEL_OUTPUT", tmp_path)) / (
        "historical" if historical else "current"
    )
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "observations.json").write_text(json.dumps(asdict(observed)) + "\n")
    serialized = observed.waiter_blocked and observed.protected_during_persistence
    policy = f"SerializedThroughCommit == {str(serialized).upper()}\n"
    (directory / "RefreshOwnership.tla").write_text("---- MODULE RefreshOwnership ----\n" + policy + "====\n")
    shutil.copyfile(_MODEL / "OAuthRefresh.tla", directory / "OAuthRefresh.tla")
    shutil.copyfile(_MODEL / "OAuthRefresh.cfg", directory / "OAuthRefresh.cfg")
    jar = Path(os.environ["OAUTH_REFRESH_TLC_JAR"]).resolve()
    assert sha256(jar.read_bytes()).hexdigest() == _TLC_SHA256
    for invariant in ("OneRefreshPerRotation", "FreshGrantRemainsUsable"):
        config = directory / f"{invariant}.cfg"
        config.write_text(f"SPECIFICATION Spec\nINVARIANT {invariant}\n")
        result = await asyncio.to_thread(
            subprocess.run,
            [
                os.environ.get("OAUTH_REFRESH_JAVA", "java"),
                "-cp",
                str(jar),
                "tlc2.TLC",
                "-workers",
                "1",
                "-config",
                config.name,
                "OAuthRefresh",
            ],
            cwd=directory,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        output = result.stdout + result.stderr
        (directory / f"{invariant}.out").write_text(output)
        print(output)
        if historical:
            assert result.returncode != 0
            assert f"Invariant {invariant} is violated" in output
        else:
            assert result.returncode == 0, output
            assert "Model checking completed. No error has been found." in output
    assert observed.fresh_token
    if historical:
        assert observed.dispatches == 2 and observed.status == "needs_reauth" and observed.second_rejected
    else:
        assert observed.dispatches == 1 and observed.status == "active" and not observed.second_rejected
