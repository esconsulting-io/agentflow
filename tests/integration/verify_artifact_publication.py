import asyncio
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from agentflow_core.artifacts import writer as artifact_service
from tests.integration.test_agent_guardrail_turns import (
    artifact_publication_observation,
    tenant,  # noqa: F401 - registers the isolated tenant fixture
    visible_artifacts,
)

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]
_ROOT = Path(__file__).resolve().parents[2]
_SOURCE = _ROOT / "verification/artifact_publication"
_TLC_SHA256 = json.loads((_ROOT / "verification/tlc.json").read_text())["sha256"]


def visibility(before, after):
    if visible_artifacts(before) == visible_artifacts(after):
        return "unchanged"
    if any(artifact.content.get("content") == "Unreviewed proposal." for artifact in after):
        return "candidate"
    return "changed"


async def probe_policy(monkeypatch, *, historical):
    observations = {}
    with monkeypatch.context() as patch:
        if historical:
            namespace = dict(vars(artifact_service))
            exec(
                compile(
                    (_SOURCE / "conversation_only_scope.fixture").read_text(), "conversation_only_scope.fixture", "exec"
                ),
                namespace,
            )
            patch.setattr(artifact_service, "_draft_write_scope", namespace["_delegated_scope"])
        for kind in ("new", "revision"):
            observations[kind] = {}
            for outcome in ("accepted", "rejected", "stopped"):
                with patch.context() as case_patch:
                    before, pending, after = await artifact_publication_observation(
                        case_patch, revision=kind == "revision", outcome=outcome
                    )
                observations[kind][outcome] = {
                    "pending": visibility(before, pending),
                    "settled": visibility(before, after),
                }
    pending_fields, settled_fields = [], []
    for kind, cases in observations.items():
        pending = {case["pending"] for case in cases.values()}
        assert len(pending) == 1, observations
        pending_fields.append(f'{kind} |-> "{pending.pop()}"')
        settled_fields.append(
            f"{kind} |-> [" + ", ".join(f'{outcome} |-> "{case["settled"]}"' for outcome, case in cases.items()) + "]"
        )
    policy = (
        "---- MODULE ArtifactPublicationPolicy ----\n"
        "Pending == [" + ", ".join(pending_fields) + "]\n"
        "Settled == [" + ", ".join(settled_fields) + "]\n====\n"
    )
    return policy, observations


@pytest.mark.usefixtures("tenant")
async def test_artifact_publication_model(monkeypatch, tmp_path):
    jar = Path(os.environ["ARTIFACT_PUBLICATION_TLC_JAR"]).resolve()
    assert sha256(jar.read_bytes()).hexdigest() == _TLC_SHA256
    root = Path(os.environ.get("ARTIFACT_PUBLICATION_OUTPUT", tmp_path))
    for historical in (False, True):
        directory = root / ("ef854f708" if historical else "current")
        directory.mkdir(parents=True, exist_ok=True)
        policy, observations = await probe_policy(monkeypatch, historical=historical)
        (directory / "ArtifactPublicationPolicy.tla").write_text(policy)
        (directory / "observations.json").write_text(json.dumps(observations, indent=2) + "\n")
        for name in ("ArtifactPublication.tla", "ArtifactPublication.cfg"):
            shutil.copyfile(_SOURCE / name, directory / name)
        checks = ("UnacceptedStaysPrivate", "RejectedPreservesPublished") if historical else (None,)
        for invariant in checks:
            if invariant:
                (directory / "ArtifactPublication.cfg").write_text(f"SPECIFICATION Spec\nINVARIANT {invariant}\n")
            result = await asyncio.to_thread(
                subprocess.run,
                [
                    os.environ.get("ARTIFACT_PUBLICATION_JAVA", "java"),
                    "-cp",
                    str(jar),
                    "tlc2.TLC",
                    "-workers",
                    "1",
                    "ArtifactPublication",
                ],
                cwd=directory,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            output = result.stdout + result.stderr
            (directory / f"tlc-{invariant or 'current'}.out").write_text(output)
            print(f"{directory.name}: actual chat/PostgreSQL visibility\n{json.dumps(observations)}\n{output}")
            if historical:
                assert result.returncode != 0 and f"Invariant {invariant} is violated" in output
            else:
                assert result.returncode == 0, output
