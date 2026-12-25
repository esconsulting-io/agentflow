"""Bounded replay of public run frames across replicas and browser reconnects."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
import hashlib
import json
import time
from typing import Any
from uuid import uuid4

from agentflow_core.database.job_control import root_turn_authority
from agentflow_core.models.executable import Event
from agentflow_core.streaming.artifact_draft_projection import LiveDraftWithholder
from agentflow_core.streaming.event_json import event_to_public_dict, is_trace_phase_event
from agentflow_core.utils.redis_scripts import get_redis_script
from agentflow_core.utils.serialization import safe_json_serialize

# Retain an hour after the last append. An explicit gap tells clients to load the durable conversation.
_MAX_FRAMES = 8192
_TTL = 3600
# One XREAD BLOCK wait; must stay within redis_pool.BLOCKING_COMMAND_MAX_SECONDS (readers use get_blocking_redis).
_READ_BLOCK_MS = 10_000

# The stream itself retains the producer epoch. One key keeps replay and its
# ownership/expiry atomic, including installations using Redis Cluster.
_APPEND = """
local operation, token = ARGV[1], ARGV[2]
local generation, expected_generation = tonumber(ARGV[3]), tonumber(ARGV[4])
local expected_seq = tonumber(ARGV[5])
local last = redis.call('XREVRANGE', KEYS[1], '+', '-', 'COUNT', 1)
local seq, previous = 0, {}
if #last > 0 then
    seq = tonumber(string.match(last[1][1], '^(%d+)-'))
    for index = 1, #last[1][2], 2 do previous[last[1][2][index]] = last[1][2][index+1] end
end
if operation == 'start' then
    if #last > 0 then return redis.error_reply('Run journal already has a producer') end
elseif operation == 'recover' then
    if #last == 0 then return -1 end
    local stored_generation = tonumber(previous['_generation'])
    local certified = false
    for _, value in ipairs(cjson.decode(ARGV[9])) do
        if value == stored_generation then certified = true end
    end
    if not certified or generation <= stored_generation
       or (previous['_producer_state'] ~= 'running' and previous['_producer_state'] ~= 'waiting') then
        return redis.error_reply('Run journal has no certified interrupted producer')
    end
elseif operation == 'resume' then
    if #last == 0 then return -1 end
    if previous['_producer_state'] ~= 'waiting'
       or tonumber(previous['_generation']) ~= expected_generation
       or generation <= expected_generation then
        return redis.error_reply('Run journal has no matching parked producer')
    end
else
    if #last == 0 or previous['_producer_token'] ~= token
       or previous['_producer_state'] ~= 'running' or seq ~= expected_seq then
        return redis.error_reply('Run journal producer was replaced or closed')
    end
    local stored_generation = tonumber(previous['_generation'])
    if stored_generation ~= generation and stored_generation ~= 0 then
        return redis.error_reply('Run journal producer generation changed')
    end
end
seq = seq + 1
local state = 'running'
if operation == 'suspend' then state = 'waiting' end
if operation == 'finish' then state = 'finished' end
local fields = {'_producer_token', token, '_generation', tostring(generation), '_producer_state', state}
local supplied = cjson.decode(ARGV[6])
for key, value in pairs(supplied) do table.insert(fields, key); table.insert(fields, value) end
redis.call('XADD', KEYS[1], 'MAXLEN', '=', ARGV[7], tostring(seq)..'-0', unpack(fields))
redis.call('EXPIRE', KEYS[1], ARGV[8])
return seq
"""


class RunReplayExpired(Exception):
    """The requested initial frame or subsequent prefix is no longer retained."""


class RunEventJournal:
    def __init__(self, redis: Any, tenant: str, conversation: str, root_call_id: str, *, run_id: str | None = None):
        identity = json.dumps([tenant, conversation, root_call_id], separators=(",", ":")).encode()
        self.key = f"agentflow:run_events:{hashlib.sha256(identity).hexdigest()}"
        self.conversation_id = conversation
        self.root_call_id = root_call_id
        self.run_id = run_id
        self.redis = redis
        self._seq = 0
        self._append_lock = asyncio.Lock()
        self._producer_token = uuid4().hex
        self._generation = 0
        self._suspended = False
        self._withholder = LiveDraftWithholder()

    def parse_cursor(self, cursor: str | None) -> int:
        if cursor is None:
            return 0
        prefix = self.root_call_id + ":"
        value = cursor.removeprefix(prefix)
        if not cursor.startswith(prefix) or not value.isascii() or not value.isdecimal() or len(value) > 19:
            raise ValueError("Invalid run event cursor")
        seq = int(value)
        if str(seq) != value or seq < 1:
            raise ValueError("Invalid run event cursor")
        return seq

    def _capture_generation(self) -> None:

        lease = root_turn_authority.current_root_turn()
        if lease is not None:
            lease.check()
            if lease.authority.conversation_id != self.conversation_id or lease.root_call_id != self.root_call_id:
                raise ValueError("Run journal does not belong to the bound root producer")
            self._generation = lease.authority.generation

    async def _append(
        self,
        fields: dict[str, str],
        *,
        operation: str = "append",
        previous_generation: int = 0,
        previous_generations: list[int] | None = None,
    ) -> None:
        async with self._append_lock:
            await self._append_unlocked(
                fields,
                operation=operation,
                previous_generation=previous_generation,
                previous_generations=previous_generations,
            )

    async def _append_unlocked(
        self,
        fields: dict[str, str],
        *,
        operation: str = "append",
        previous_generation: int = 0,
        previous_generations: list[int] | None = None,
    ) -> None:
        self._capture_generation()
        async with asyncio.timeout(2):
            seq = await get_redis_script(self.redis, _APPEND)(
                keys=[self.key],
                args=[
                    operation,
                    self._producer_token,
                    self._generation,
                    previous_generation,
                    self._seq,
                    json.dumps(fields),
                    _MAX_FRAMES,
                    _TTL,
                    json.dumps(previous_generations or []),
                ],
            )
        if seq == -1:
            raise RunReplayExpired()
        self._seq = seq

    async def start(self) -> None:
        await self._append({"state": "started"}, operation="start")

    async def suspend(self) -> None:
        """End this producer phase while connected replay readers keep waiting."""
        await self._append({"state": "waiting"}, operation="suspend")
        self._suspended = True

    async def resume(self, *, previous_generation: int) -> None:
        """Continue only the parked epoch named by the actual new PostgreSQL owner.

        Missing/expired replay is not reconstructed. The caller continues its
        durable work and clients use the conversation snapshot recovery path.
        """

        if root_turn_authority.current_root_turn() is None:
            raise ValueError("Run journal resume requires the bound root successor")
        if type(previous_generation) is not int or previous_generation < 1:
            raise ValueError("Run journal resume requires its original producer generation")
        await self._append({"state": "resumed"}, operation="resume", previous_generation=previous_generation)

    async def recover(self, *, previous_generations: list[int]) -> None:
        """Replace only a DB-certified interrupted epoch, including a lost handoff.

        The approval successor supplies its committed bounded issuer lineage;
        arbitrary earlier producers and terminal streams cannot be taken over.
        """

        if root_turn_authority.current_root_turn() is None:
            raise ValueError("Run journal recovery requires the bound root successor")
        if (
            not previous_generations
            or len(previous_generations) > 3
            or any(type(value) is not int or value < 1 for value in previous_generations)
            or previous_generations != sorted(set(previous_generations))
        ):
            raise ValueError("Run journal recovery requires a bounded certified lineage")
        await self._append({"state": "resumed"}, operation="recover", previous_generations=previous_generations)

    async def finish(self) -> None:
        if not self._suspended:
            await self._append({"state": "finished"}, operation="finish")

    async def publish(self, event: Any, *, include_trace_phases: bool) -> dict[str, Any] | None:
        # Preparation tasks and tool progress may publish concurrently through
        # one producer. Allocate the public frame ID under the same local lock
        # as its atomic Redis append; competing producer tokens still fail CAS.
        async with self._append_lock:
            return await self._publish_unlocked(event, include_trace_phases=include_trace_phases)

    async def _publish_unlocked(self, event: Any, *, include_trace_phases: bool) -> dict[str, Any] | None:
        if isinstance(event, Event):
            trace_only = is_trace_phase_event(event)
            if trace_only and not include_trace_phases:
                return None
            if event.seq is None:
                raise ValueError("Run event has no producer sequence")
            payload = await self._withholder.project(event_to_public_dict(event))
        else:
            trace_only = False
            payload = safe_json_serialize(event, max_depth=None)
            if not isinstance(payload, dict):
                raise TypeError("Public run event must be an object")
        if payload.get("type") in {"stream_accepted", "stream_run_started"}:
            content = payload["content"]
            if run_id := content.get("conversation_run_id"):
                if self.run_id is not None and self.run_id != run_id:
                    raise ValueError("Run identity changed during journal publication")
                self.run_id = run_id
                payload = {**payload, "content": {**content, "run_events_url": f"/api/v1/runs/{run_id}/events"}}
        frame = {**payload, "conversation_id": self.conversation_id}
        if self.run_id is not None:
            frame["run_id"] = self.run_id
        if trace_only:
            return {**frame, "sse_id": f"{self.root_call_id}:{self._seq}"}
        frame.update(event_seq=self._seq + 1, sse_id=f"{self.root_call_id}:{self._seq + 1}")
        frame.setdefault("seq", self._seq + 1)
        await self._append_unlocked(
            {"frame": json.dumps(frame, ensure_ascii=False, separators=(",", ":"), allow_nan=False)}
        )
        return frame

    async def check_cursor(self, after: int) -> bool:
        """Check the retained interval before opening an HTTP stream."""
        async with asyncio.timeout(2), self.redis.pipeline(transaction=True) as pipe:
            pipe.xrange(self.key, count=1)
            pipe.xrevrange(self.key, count=1)
            first, last = await pipe.execute()
        if not first or int(first[0][0].split("-")[0]) > after + 1:
            raise RunReplayExpired()
        high = int(last[0][0].split("-")[0])
        if after > high:
            raise ValueError("Run event cursor exceeds the latest published frame")
        return after == high and last[0][1].get("state") == "finished"

    async def frames(
        self, after: int, *, renew: Callable[[bool], Awaitable[None]], can_read: Callable[[], Awaitable[bool]]
    ) -> AsyncIterator[dict[str, Any]]:
        last_refresh = time.monotonic()
        while True:
            batches = await self.redis.xread({self.key: f"{after}-0"}, count=64, block=_READ_BLOCK_MS)
            if not batches and await self.check_cursor(after):
                return
            # A subscription can outlive its conversation grant. Authorize the page
            # after the blocking read and before forwarding any of its retained frames.
            if not await can_read():
                return
            if not batches or time.monotonic() - last_refresh >= 10:
                await renew(not batches)
                last_refresh = time.monotonic()
            if not batches:
                continue
            for event_id, fields in batches[0][1]:
                seq = int(event_id.split("-")[0])
                if seq != after + 1:
                    raise RunReplayExpired()
                after = seq
                if fields.get("state") == "finished":
                    return
                if "frame" in fields:
                    yield json.loads(fields["frame"])
