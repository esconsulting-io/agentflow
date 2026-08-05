"""Extract compact summaries from eval trace JSON stored in local R2."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3

from scripts.eval.failure_report.models import TraceSummary


class TraceReader:
    """Load trace blobs from miniflare R2 and produce LLM-friendly digests."""

    def __init__(self, r2_db_path: Path, blobs_dir: Path) -> None:
        self._r2 = sqlite3.connect(r2_db_path)
        self._blobs_dir = blobs_dir
        self._blob_cache: dict[str, bytes] = {}

    def close(self) -> None:
        self._r2.close()
        self._blob_cache.clear()

    @staticmethod
    def _parse_blob_json(raw: bytes, *, object_size: int | None = None) -> dict | None:
        candidates: list[bytes] = []
        if object_size is not None and object_size >= 0:
            if len(raw) >= object_size:
                candidates.extend([raw[:object_size], raw[-object_size:]])
            else:
                candidates.append(raw)
        else:
            candidates.append(raw)

        seen: set[bytes] = set()
        for candidate in candidates:
            if candidate in seen:
                continue
            seen.add(candidate)
            text = candidate.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                start = candidate.find(b"{")
                if start < 0:
                    continue
                try:
                    parsed = json.loads(candidate[start:].decode("utf-8", errors="replace"))
                except json.JSONDecodeError:
                    continue
            if isinstance(parsed, dict):
                return parsed
        return None

    def _load_trace_json(self, r2_key: str) -> dict | None:
        row = self._r2.execute(
            "SELECT blob_id, size FROM _mf_objects WHERE key = ?",
            (r2_key,),
        ).fetchone()
        if not row:
            return None

        blob_id, object_size = row[0], row[1]
        if blob_id not in self._blob_cache:
            blob_path = self._blobs_dir / blob_id
            if not blob_path.exists():
                return None
            self._blob_cache[blob_id] = blob_path.read_bytes()

        return self._parse_blob_json(self._blob_cache[blob_id], object_size=object_size)

    @staticmethod
    def _extract_text(content: object) -> str:
        if isinstance(content, str):
            return content.strip()
        if not isinstance(content, dict):
            return ""
        for key in ("result", "text", "output", "message"):
            value = content.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        result = content.get("result")
        if isinstance(result, dict):
            for key in ("text", "output", "message"):
                value = result.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
            if isinstance(result.get("content"), str):
                return str(result["content"]).strip()
        return ""

    def summarize(self, r2_key: str) -> TraceSummary:
        trace = self._load_trace_json(r2_key)
        if not trace:
            return TraceSummary(trace_available=False)

        events = trace.get("events")
        if not isinstance(events, list):
            return TraceSummary(trace_available=False)

        tools: list[str] = []
        sub_agents: list[str] = []
        errors: list[str] = []
        root_agent_call_id: str | None = None
        final_response = ""

        for event in events:
            if not isinstance(event, dict):
                continue
            event_type = event.get("type")
            metadata = event.get("metadata") if isinstance(event.get("metadata"), dict) else {}
            content = event.get("content") if isinstance(event.get("content"), dict) else {}
            call_type = metadata.get("call_type")
            name = content.get("name") if isinstance(content.get("name"), str) else None

            if event_type == "start" and metadata.get("call_type") == "agent" and not root_agent_call_id:
                root_agent_call_id = str(event.get("call_id") or "")

            if event_type == "start" and name:
                if call_type == "tool":
                    tools.append(name)
                elif call_type == "sub_agent":
                    sub_agents.append(name)

            if event_type == "error":
                message = event.get("message") or metadata.get("error") or metadata.get("message")
                if isinstance(message, str) and message.strip():
                    errors.append(message.strip())

            if event_type == "end" and root_agent_call_id and event.get("call_id") == root_agent_call_id:
                text = self._extract_text(content)
                if text:
                    final_response = text

        if not final_response:
            final_response = self._extract_text(trace.get("response"))

        return TraceSummary(
            tools=tools,
            sub_agents=sub_agents,
            final_response=final_response,
            errors=errors[:5],
            trace_available=True,
        )
