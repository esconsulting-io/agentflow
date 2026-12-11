"""Exercise the public clients against an HTTP stream that stays open until the reader cancels."""

import asyncio
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import unittest
from urllib.parse import parse_qs

from agentflow import AsyncClient, Client, RefreshingBearer
from agentflow.generated.models import BaseAgentRequest


@contextmanager
def fixture():
    closed = threading.Event()
    requests = []
    event = {"type": "delta", "content": "first", "call_id": "root", "metadata": {}}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            requests.append((self.path, self.headers.get("Authorization"), body))
            if self.path == "/oauth/token":
                self.reply(200, {"access_token": "fresh", "refresh_token": "rotated"})
            elif self.headers.get("Authorization") != "Bearer fresh":
                self.reply(401, {})
            elif self.path == "/api/v1/agents/a/chat":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
                self.wfile.flush()
                self.connection.settimeout(5)
                if self.connection.recv(1) == b"":
                    closed.set()
            elif self.path == "/api/v1/runs/run-1/cancel":
                self.reply(
                    200,
                    {
                        "success": True,
                        "message": "cancelled",
                        "run_id": "run-1",
                        "conversation_id": "c",
                        "message_id": "m",
                        "root_call_id": None,
                        "status": "cancelled",
                        "fully_cancelled": True,
                        "retryable": False,
                        "system_event_written": True,
                        "authority": "owner",
                    },
                )
            else:
                self.reply(404, {})

        def reply(self, status, data):
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(data).encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            endpoint = f"http://127.0.0.1:{server.server_port}"
            auth = RefreshingBearer(
                access_token="expired",
                refresh_token="first-token",
                client_id="cli",
                token_url=endpoint + "/oauth/token",
            )
            yield endpoint, auth, closed, event
            assert auth.refresh_token == "rotated"
            assert [(url, bearer) for url, bearer, _ in requests] == [
                ("/api/v1/agents/a/chat", "Bearer expired"),
                ("/oauth/token", None),
                ("/api/v1/agents/a/chat", "Bearer fresh"),
                ("/api/v1/runs/run-1/cancel", "Bearer fresh"),
            ]
            assert json.loads(requests[0][2]) == json.loads(requests[2][2])
            assert parse_qs(requests[1][2].decode()) == {
                "grant_type": ["refresh_token"],
                "refresh_token": ["first-token"],
                "client_id": ["cli"],
            }
        finally:
            server.shutdown()
            worker.join()


class GeneratedClientsTest(unittest.TestCase):
    def test_sync(self):
        with fixture() as (url, auth, closed, event), Client(base_url=url, auth=auth) as client:
            chat = client.protocols.agent_execution.chat_with_agent_api_v1_agents__agent_id__chat_post
            with chat.open(agent_id="a", body=BaseAgentRequest(message="hello", message_id="m")) as stream:
                self.assertEqual(next(stream).data.model_dump(exclude_unset=True), event)
            self.assertTrue(closed.wait(3))
            receipt = client.runs.cancel_conversation_run_api_v1_runs__run_id__cancel_post(run_id="run-1")
            self.assertTrue(receipt.fully_cancelled)

    def test_async(self):
        asyncio.run(asyncio.wait_for(self.exercise_async(), 8))

    async def exercise_async(self):
        with fixture() as (url, auth, closed, event):
            async with AsyncClient(base_url=url, auth=auth) as client:
                chat = client.protocols.agent_execution.chat_with_agent_api_v1_agents__agent_id__chat_post
                async with await chat.open(
                    agent_id="a", body=BaseAgentRequest(message="hello", message_id="m")
                ) as stream:
                    self.assertEqual((await anext(stream)).data.model_dump(exclude_unset=True), event)
                self.assertTrue(await asyncio.to_thread(closed.wait, 3))
                receipt = await client.runs.cancel_conversation_run_api_v1_runs__run_id__cancel_post(run_id="run-1")
                self.assertTrue(receipt.fully_cancelled)


if __name__ == "__main__":
    unittest.main()
