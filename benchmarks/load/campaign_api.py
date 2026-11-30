"""Authenticated campaign fixtures and durable, object-scoped cleanup."""

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import subprocess
import time
from typing import Any
import uuid

import httpx
from pydantic import ValidationError

from benchmarks.load.campaign_config import Campaign, Credential
from benchmarks.load.chat_events import COMPLETED, parse_events, turn_outcome

CREDENTIAL_REQUEST_WINDOW_SECONDS = 150


@contextmanager
def campaign_lock(directory: Path):
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (directory / "run.lock").open("w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError("This campaign is already running or being cleaned up") from error
        yield


class CampaignAPI:
    def __init__(self, config: Campaign, directory: Path, run_id: str) -> None:
        self.config, self.directory, self.run_id = config, directory, run_id
        self.credentials: dict[tuple[str, str], Credential] = {}
        self.bindings: dict[tuple[str, str], tuple[str, str]] = {}
        self.resources: dict[str, dict] = {}
        self.ledger = directory / "resources.jsonl"
        if self.ledger.exists():
            contents = self.ledger.read_text()
            if contents and not contents.endswith("\n"):
                # A killed append cannot discard the earlier fsynced planned record.
                contents = contents[: contents.rfind("\n") + 1]
                self.ledger.write_text(contents)
            for line in contents.splitlines():
                resource = json.loads(line)
                if not resource["origin_id"].startswith(f"load_{run_id}_"):
                    raise RuntimeError("Ledger origin does not belong to this campaign")
                self.resources[resource["origin_id"]] = resource
                self.bindings[(resource["tenant"], resource["actor"])] = (resource["user_id"], resource["scope_key"])

    def record(self, resource: dict) -> None:
        with self.ledger.open("a") as handle:
            handle.write(json.dumps(resource) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        self.resources[resource["origin_id"]] = resource

    def refresh_credentials(self, names: list[str], valid_for: float) -> None:
        for tenant in self.config.tenants:
            if tenant.name not in names:
                continue
            subjects = set()
            for actor in tenant.actors:
                try:
                    command = subprocess.run(
                        actor.credential_command,
                        capture_output=True,
                        text=True,
                        timeout=60,
                        check=True,
                        env={**os.environ, "LOAD_TENANT": tenant.name, "LOAD_ACTOR": actor.name},
                    )
                    credential = Credential.model_validate_json(command.stdout)
                except (OSError, subprocess.SubprocessError, ValidationError) as error:
                    # Neither command output nor ValidationError may expose a bearer token.
                    raise RuntimeError(f"Credential resolution failed for {tenant.name}/{actor.name}") from error
                if credential.tenant != tenant.name or credential.expires_at <= time.time() + valid_for:
                    raise RuntimeError(f"Wrong tenant or insufficient credential lifetime: {tenant.name}/{actor.name}")
                key = (tenant.name, actor.name)
                binding = (credential.user_id, credential.scope_key)
                if credential.user_id in subjects or self.bindings.get(key, binding) != binding:
                    raise RuntimeError(f"Duplicate identity or changed identity/scope: {tenant.name}/{actor.name}")
                subjects.add(credential.user_id)
                self.bindings[key] = binding
                self.credentials[key] = credential

    @contextmanager
    def client(self, tenant: str, actor: str):
        credential = self.credentials[(tenant, actor)]
        if credential.expires_at <= time.time() + CREDENTIAL_REQUEST_WINDOW_SECONDS:
            self.refresh_credentials([tenant], CREDENTIAL_REQUEST_WINDOW_SECONDS)
            credential = self.credentials[(tenant, actor)]
        # The API authenticates the token and validates tenant selection. Never override the user id.
        with httpx.Client(
            base_url=self.config.base_url,
            headers={"Authorization": f"Bearer {credential.token}", "x-agentflow-tenant": tenant},
            timeout=130,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            yield client

    def create(self, tenant: str, actor: str) -> dict:
        resource = {
            "tenant": tenant,
            "actor": actor,
            "origin_id": f"load_{self.run_id}_{uuid.uuid4().hex}",
            "agent_id": next(item.agent_id for item in self.config.tenants if item.name == tenant),
            "user_id": self.credentials[(tenant, actor)].user_id,
            "scope_key": self.credentials[(tenant, actor)].scope_key,
            "conversation_id": None,
            "deleted": False,
        }
        self.record(resource)  # Written before the request, including for an ambiguous timeout.
        return self.resolve_resource(resource)

    def resolve_resource(self, resource: dict) -> dict:
        with self.client(resource["tenant"], resource["actor"]) as client:
            response = client.post(
                "/api/v1/conversations",
                json={
                    "agent_id": resource["agent_id"],
                    "title": f"Load campaign {self.run_id}",
                    "origin_type": "user_chat",
                    "origin_id": resource["origin_id"],
                    "origin_metadata": {"load_campaign": self.run_id},
                },
            )
            response.raise_for_status()
            conversation = response.json()["conversation"]
            if (
                conversation["origin_id"] != resource["origin_id"]
                or conversation["owner_user_id"] != resource["user_id"]
            ):
                raise RuntimeError("Created conversation did not match the campaign origin and authenticated owner")
            resource = {**resource, "conversation_id": conversation["id"]}
            self.record(resource)
            return resource

    def prepare(self) -> list[dict]:
        prepared = []
        # Refuse an unsupported stage before creating any remote fixtures.
        self.refresh_credentials(
            [tenant.name for tenant in self.config.tenants],
            self.config.duration_seconds + self.config.drain_seconds + CREDENTIAL_REQUEST_WINDOW_SECONDS,
        )
        for tenant in self.config.tenants:
            actors = []
            for actor in tenant.actors:
                # Conversation creation validates the supplied agent and authenticated owner.
                # Agent discovery requires a human session and is outside this API workload.
                fixtures = [self.create(tenant.name, actor.name) for _ in range(self.config.seed_conversations)]
                if "chat" in self.config.profiles:
                    self.warm_turn(fixtures[0])
                targets = [
                    {"name": "conversations", "path": "/api/v1/conversations?limit=20"},
                    {"name": "conversation", "path": f"/api/v1/conversations/{fixtures[0]['conversation_id']}"},
                    {"name": "timeline", "path": f"/api/v1/conversations/{fixtures[0]['conversation_id']}/timeline"},
                ]
                with self.client(tenant.name, actor.name) as client:
                    for target in targets:
                        response = client.get(target["path"])
                        if response.status_code != 200:
                            raise RuntimeError(f"Read preflight failed: {tenant.name}/{actor.name}/{target['name']}")
                actors.append(
                    {
                        "name": actor.name,
                        "targets": targets,
                        "fixture_ids": [item["conversation_id"] for item in fixtures],
                    }
                )
            prepared.append({"name": tenant.name, "agent_id": tenant.agent_id, "actors": actors})
        return prepared

    def warm_turn(self, resource: dict) -> None:
        with self.client(resource["tenant"], resource["actor"]) as client:
            response = client.post(
                f"/api/v1/agents/{resource['agent_id']}/chat",
                json={
                    "conversation_id": resource["conversation_id"],
                    "message_id": f"msg_{uuid.uuid4().hex}",
                    "message": self.config.prompt,
                    "model": self.config.model,
                    "stream": True,
                },
            )
        expected = self.config.expected_answer if self.config.inference == "mocked" else None
        if response.status_code != 200 or turn_outcome(parse_events(response.text), expected) != COMPLETED:
            raise RuntimeError(f"Chat preflight failed for {resource['tenant']}/{resource['actor']}")

    def cleanup(self, conversation_ids: set[str] | None = None) -> dict[str, Any]:
        pending = [
            resource
            for resource in self.resources.values()
            if not resource["deleted"] and (conversation_ids is None or resource["conversation_id"] in conversation_ids)
        ]
        failures = []
        unavailable = set()
        for tenant in sorted({resource["tenant"] for resource in pending}):
            try:
                self.refresh_credentials([tenant], CREDENTIAL_REQUEST_WINDOW_SECONDS)
            except RuntimeError:
                unavailable.add(tenant)
        for resource in pending:
            try:
                if resource["tenant"] in unavailable:
                    raise RuntimeError("Cleanup credentials unavailable; retry cleanup")
                if resource["conversation_id"] is None:
                    # Recover an ambiguous POST using only this run's random, idempotent origin.
                    resource = self.resolve_resource(resource)
                with self.client(resource["tenant"], resource["actor"]) as client:
                    path = f"/api/v1/conversations/{resource['conversation_id']}"
                    metadata = client.get(path)
                    if metadata.status_code != 404:
                        metadata.raise_for_status()
                        conversation = metadata.json()
                        if (
                            conversation["origin_id"] != resource["origin_id"]
                            or conversation["owner_user_id"] != resource["user_id"]
                        ):
                            raise RuntimeError("Ownership mismatch during cleanup")
                        timeline = client.get(path + "/runs").raise_for_status().json()
                        # Runs and their IDs come only from this owned conversation, never from cancel/all.
                        for run in timeline["runs"]:
                            if run["status"] in {"queued", "running", "waiting_for_user"}:
                                client.post(f"/api/v1/runs/{run['id']}/cancel").raise_for_status()
                        if any(run["status"] in {"queued", "running", "waiting_for_user"} for run in timeline["runs"]):
                            time.sleep(self.config.drain_seconds)
                            remaining = client.get(path + "/runs").raise_for_status().json()["runs"]
                            if any(run["status"] in {"queued", "running", "waiting_for_user"} for run in remaining):
                                raise RuntimeError("Owned conversation still has active runs; retry cleanup")
                        client.delete(path).raise_for_status()
                    if client.get(path).status_code != 404:
                        raise RuntimeError("Conversation removal could not be verified")
                self.record({**resource, "deleted": True})
            except (httpx.HTTPError, KeyError, RuntimeError):
                failures.append(resource["origin_id"])
        return {"remaining": len(failures), "errors": failures}
