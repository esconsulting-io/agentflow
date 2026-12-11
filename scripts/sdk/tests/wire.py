"""Check installed Python operations against the snapshot and the live Core preview endpoint."""

import json
import os
from pathlib import Path

from agentflow import Client
from agentflow.generated.client import _operations
from agentflow.generated.client.bodies import FieldPart, FilePart, MultipartBody
from agentflow.generated.client.errors import APIStatusError
import httpx2

fixture = json.loads(Path(__file__).with_name("wire.json").read_text())
spec = json.loads(Path(os.environ["SDK_TEST_SPEC"]).read_bytes())
plans = {p.operation_id: p for name, p in vars(_operations).items() if name.startswith("OPERATION_")}
with Client(base_url=os.environ["SDK_TEST_ENDPOINT"], auth=httpx2.Auth()) as client:
    # Tags can normalize to the same Python name (e.g. Agents and agents).
    # Inspect the installed public resource objects so both groups are covered.
    methods = {
        method
        for group in dir(client)
        if not group.startswith("_") and type(resource := getattr(client, group)).__name__.endswith("Resource")
        for method in dir(resource)
        if method in plans and callable(getattr(resource, method))
    }
    for path, item in spec["paths"].items():
        for method, operation in item.items():
            if "operationId" not in operation:
                continue
            name = operation["operationId"]
            assert name in methods, name
            plan = plans[name]
            assert (plan.method, plan.path) == (method.upper(), path), name
            media = {
                m
                for status, response in operation["responses"].items()
                if status.startswith("2")
                for m in response.get("content", {})
            }
            assert set((plan.responses.accept or "").split(", ")) - {""} == media, name
            if "text/event-stream" in media:
                group = getattr(client.protocols, operation["tags"][0].replace("-", "_"))
                assert callable(getattr(group, name).open), name

    file = FilePart("files", fixture["text"].encode(), fixture["filename"], "text/plain")
    preview = client.knowledge_bases.preview_knowledge_base_api_v1_knowledge_bases_preview_post
    result = preview(body=MultipartBody((file,)), response_media_type="application/json")
    assert result.preview.files[0].original_name == fixture["filename"]
    stream = client.protocols.knowledge_bases.preview_knowledge_base_api_v1_knowledge_bases_preview_post
    with stream.open(body=MultipartBody((file, FieldPart("stream", True)))) as reader:
        events = [event.data.root for event in reader]
    assert [event.type for event in events] == fixture["events"]
    assert events[1].original_name == fixture["filename"]
    assert events[-1].metrics.total_files_sampled == 1
    try:
        preview(body=MultipartBody((FieldPart("stream", False),)))
    except APIStatusError as exc:
        assert exc.status_code == fixture["invalidStatus"]
    else:
        raise AssertionError("Core accepted a preview without a file")


def replay(request):
    assert request.url.path == "/api/v1/runs/run-1/events"
    return httpx2.Response(
        200,
        headers={"Content-Type": "text/event-stream"},
        content=f"data: {json.dumps(fixture['runEvent'])}\n\n".encode(),
    )


with (
    httpx2.Client(transport=httpx2.MockTransport(replay)) as transport,
    Client(base_url="https://fixture.invalid", http_client=transport, auth=httpx2.Auth()) as client,
):
    replay_run = client.protocols.runs.get_run_events_api_v1_runs__run_id__events_get
    with replay_run.open(run_id="run-1") as reader:
        assert [event.data.model_dump(exclude_unset=True) for event in reader] == [fixture["runEvent"]]
