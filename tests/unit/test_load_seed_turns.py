"""How the load seeder (benchmarks/load/seed.py) treats a chat turn whose live stream was cut off."""

import asyncio
import json

import httpx
import pytest

from benchmarks.load import seed

DETACHED = [
    {"type": "stream_run_started", "call_id": "root", "root_call_id": "root", "run_id": "run-1"},
    {"type": "stream_detached", "call_id": "root", "root_call_id": "root", "content": {"reason": "replay_unavailable"}},
]


def _api(run_statuses: list[str], calls: list[str]) -> httpx.MockTransport:
    remaining = iter(run_statuses)

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}")
        if request.method == "POST":
            return httpx.Response(200, text="".join(f"data: {json.dumps(event)}\n\n" for event in DETACHED))
        return httpx.Response(200, json={"status": next(remaining)})

    return httpx.MockTransport(respond)


@pytest.fixture(autouse=True)
def _poll_without_waiting(monkeypatch):
    real_sleep = asyncio.sleep
    monkeypatch.setattr(seed.asyncio, "sleep", lambda _seconds: real_sleep(0))


async def test_detached_turn_waits_for_its_run_instead_of_sending_the_turn_again():
    calls: list[str] = []
    async with httpx.AsyncClient(transport=_api(["running", "completed"], calls), base_url="http://api") as client:
        await seed.write_turns(client, "agent", "conv", turns=1)

    run = "GET /api/v1/conversations/conv/runs/run-1"
    assert calls == ["POST /api/v1/agents/agent/chat", run, run]


async def test_detached_turn_whose_run_failed_still_stops_the_seed():
    calls: list[str] = []
    async with httpx.AsyncClient(transport=_api(["failed", "failed"], calls), base_url="http://api") as client:
        with pytest.raises(RuntimeError, match="Seed turn 0 in conv ended as failed"):
            await seed.write_turns(client, "agent", "conv", turns=1)

    assert calls.count("POST /api/v1/agents/agent/chat") == 2
