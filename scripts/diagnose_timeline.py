"""End-to-end diagnostic: simulates timeline builder + frontend processing."""

import asyncio
import os
import sys

# Add the agentflow directory to the path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from framework.database.base import AGENT_TEXT_PART_TYPE


async def main():
    engine = create_async_engine("postgresql+asyncpg://postgres:postgres@localhost:5432/syncly")
    async with engine.connect() as conn:
        r = await conn.execute(text("SELECT id FROM conversations ORDER BY created_at DESC LIMIT 1"))
        conv_id = r.scalar()
        print(f"Conversation: {conv_id}\n")

        r = await conn.execute(
            text("""
            SELECT id, seq, part_type, call_id, parent_call_id, root_call_id,
                   tool_name, status, content, started_at, completed_at, duration_ms,
                   display_metadata, output_data, error_info
            FROM conversation_parts
            WHERE conversation_id = :cid
            ORDER BY seq
        """),
            {"cid": conv_id},
        )
        rows = r.all()

        # Build part objects (simulate ConversationPartData)
        class Part:
            def __init__(self, row):
                (
                    self.id,
                    self.seq,
                    self.part_type,
                    self.call_id,
                    self.parent_call_id,
                    self.root_call_id,
                    self.tool_name,
                    self.status,
                    self.content,
                    self.started_at,
                    self.completed_at,
                    self.duration_ms,
                    self.display_metadata,
                    self.output_data,
                    self.error_info,
                ) = row

        parts = [Part(r) for r in rows]

        # ===== SIMULATE _build_timeline_from_parts =====
        root_parts = []
        children_by_parent = {}
        for p in parts:
            if p.parent_call_id is None:
                root_parts.append(p)
            else:
                children_by_parent.setdefault(p.parent_call_id, []).append(p)

        print("=== Root parts ===")
        for p in root_parts:
            print(
                f"  seq={p.seq} type={p.part_type} "
                f"call_id=...{(p.call_id or '')[-12:]} "
                f"content={repr((p.content or '')[:60])}"
            )

        print("\n=== Children groups ===")
        for parent_id, children in children_by_parent.items():
            print(f"  parent=...{parent_id[-12:]}: {len(children)} children")
            for c in children:
                print(
                    f"    seq={c.seq} type={c.part_type} "
                    f"call_id=...{(c.call_id or '')[-12:]} "
                    f"tool={c.tool_name or ''} "
                    f"content={repr((c.content or '')[:50])}"
                )

        # Build turns
        turns = []
        current_turn = []
        for p in root_parts:
            if p.part_type == "user":
                if current_turn:
                    turns.append(current_turn)
                current_turn = [p]
            else:
                current_turn.append(p)
        if current_turn:
            turns.append(current_turn)

        print(f"\n=== Turns: {len(turns)} ===")
        for i, turn in enumerate(turns):
            print(f"  Turn {i}: {[(p.seq, p.part_type) for p in turn]}")

        # Process the first turn
        turn_parts = turns[0]
        agent_parts = [p for p in turn_parts if p.part_type == AGENT_TEXT_PART_TYPE]
        root_call_id = agent_parts[0].call_id if agent_parts else None

        print("\n=== Agent parts (root-level) ===")
        for ap in agent_parts:
            print(f"  seq={ap.seq} call_id=...{(ap.call_id or '')[-12:]} content_len={len(ap.content or '')}")

        exec_parts = children_by_parent.get(root_call_id, []) if root_call_id else []
        exec_parts = [p for p in exec_parts if p.part_type in ("tool_request", "sub_agent_request")]
        print("\n=== Exec parts (children of root agent) ===")
        for ep in exec_parts:
            print(f"  seq={ep.seq} type={ep.part_type} call_id=...{(ep.call_id or '')[-12:]} tool={ep.tool_name}")

        # Build unified events
        def _tool_events(ep):
            events = []
            call_type = ep.part_type
            events.append(
                {
                    "type": "start",
                    "call_id": ep.call_id,
                    "parent_call_id": ep.parent_call_id,
                    "call_type": call_type,
                    "call_name": ep.tool_name,
                    "seq": ep.seq,
                    "timestamp": ep.started_at.isoformat() if ep.started_at else None,
                }
            )
            if ep.call_id and ep.call_id in children_by_parent:
                for child in children_by_parent[ep.call_id]:
                    if child.part_type == AGENT_TEXT_PART_TYPE and child.content:
                        events.append(
                            {
                                "type": "delta",
                                "call_id": ep.call_id,
                                "parent_call_id": ep.parent_call_id,
                                "call_type": call_type,
                                "content_len": len(child.content),
                                "seq": child.seq,
                                "timestamp": child.started_at.isoformat() if child.started_at else None,
                            }
                        )
                    elif child.part_type in ("tool_request", "sub_agent_request"):
                        events.extend(_tool_events(child))
            if ep.status == "completed" and ep.completed_at:
                events.append(
                    {
                        "type": "end",
                        "call_id": ep.call_id,
                        "parent_call_id": ep.parent_call_id,
                        "call_type": call_type,
                        "seq": ep.seq,
                        "output_data_len": len(str(ep.output_data or "")),
                        "timestamp": ep.completed_at.isoformat() if ep.completed_at else None,
                    }
                )
            return events

        unified_events = []
        # Agent start
        if root_call_id and exec_parts:
            first = agent_parts[0]
            unified_events.append(
                {
                    "type": "start",
                    "call_id": root_call_id,
                    "parent_call_id": None,
                    "call_type": "agent",
                    "seq": first.seq - 1 if first.seq > 0 else 0,
                    "timestamp": first.started_at.isoformat() if first.started_at else None,
                }
            )
        # Agent deltas
        for ap in agent_parts:
            if ap.content:
                unified_events.append(
                    {
                        "type": "delta",
                        "call_id": root_call_id,
                        "parent_call_id": None,
                        "call_type": "agent",
                        "content_len": len(ap.content),
                        "seq": ap.seq,
                        "timestamp": ap.started_at.isoformat() if ap.started_at else None,
                    }
                )
        # Tool/sub-agent events
        for ep in exec_parts:
            unified_events.extend(_tool_events(ep))
        # Agent end
        if root_call_id and exec_parts:
            last = agent_parts[-1]
            unified_events.append(
                {
                    "type": "end",
                    "call_id": root_call_id,
                    "parent_call_id": None,
                    "call_type": "agent",
                    "seq": last.seq,
                    "timestamp": last.started_at.isoformat() if last.started_at else None,
                }
            )

        # Sort
        unified_events.sort(key=lambda e: (e.get("seq", 0), 0 if e["type"] == "start" else 1))

        print("\n=== Unified events (sorted by seq) ===")
        for i, ev in enumerate(unified_events):
            cid = "..." + (ev["call_id"] or "")[-12:]
            pcid = "..." + (ev.get("parent_call_id") or "NULL")[-12:]
            extra = f" content_len={ev.get('content_len', '')}" if "content_len" in ev else ""
            extra += f" output_len={ev.get('output_data_len', '')}" if "output_data_len" in ev else ""
            ts = str(ev.get("timestamp", ""))[-15:] if ev.get("timestamp") else "NULL"
            print(
                f"  {i:>2}. seq={ev['seq']:>4} {ev['type']:<6} "
                f"call_type={ev.get('call_type', ''):<10} "
                f"call_id={cid:<15} parent={pcid:<15} "
                f"ts={ts}{extra}"
            )

        # ===== SIMULATE FRONTEND processTimelineEvents =====
        print("\n=== Frontend simulation ===")
        containers = {}
        root_containers = []
        for ev in unified_events:
            cid = ev["call_id"]
            if cid not in containers:
                containers[cid] = {
                    "id": cid,
                    "call_id": cid,
                    "parent_call_id": ev.get("parent_call_id"),
                    "call_type": ev.get("call_type", "agent"),
                    "call_name": ev.get("call_name"),
                    "chunks": [],
                    "children": [],
                }
                if not ev.get("parent_call_id"):
                    root_containers.append(containers[cid])
            containers[cid]["chunks"].append(ev)

        # Link children
        for c in containers.values():
            pcid = c["parent_call_id"]
            if pcid and pcid in containers:
                parent = containers[pcid]
                if c not in parent["children"]:
                    parent["children"].append(c)

        print("  Containers:")
        for cid, c in containers.items():
            short = "..." + cid[-12:]
            parent_short = "..." + (c["parent_call_id"] or "ROOT")[-12:]
            chunk_types = [ch["type"] for ch in c["chunks"]]
            child_names = [ch.get("call_name", "?") for ch in c["children"]]
            print(
                f"    {short} parent={parent_short} "
                f"type={c['call_type']:<10} "
                f"chunks={chunk_types} children={child_names}"
            )

        # Check sub-agent container
        sa_containers = [c for c in containers.values() if c["call_type"] == "sub_agent"]
        for sa in sa_containers:
            print(f"\n  Sub-agent container: ...{sa['call_id'][-12:]}")
            delta_events = [ch for ch in sa["chunks"] if ch["type"] == "delta"]
            print(f"    Delta events: {len(delta_events)}")
            for d in delta_events:
                print(
                    f"      seq={d['seq']} "
                    f"ts={str(d.get('timestamp', ''))[-15:]} "
                    f"content_len={d.get('content_len', '?')}"
                )

            child_tools = sa["children"]
            print(f"    Child tool containers: {len(child_tools)}")
            for ct in child_tools:
                start_ev = next((ch for ch in ct["chunks"] if ch["type"] == "start"), None)
                ts = str(start_ev.get("timestamp", ""))[-15:] if start_ev else "?"
                print(f"      {ct.get('call_name', '?')} ts={ts}")

            # Simulate groupConsecutiveDeltas
            if delta_events and child_tools:
                tool_start_times = []
                for ct in child_tools:
                    se = next((ch for ch in ct["chunks"] if ch["type"] == "start"), None)
                    if se and se.get("timestamp"):
                        from datetime import datetime

                        t = datetime.fromisoformat(se["timestamp"])
                        tool_start_times.append(t.timestamp() * 1000)

                sorted_deltas = sorted(
                    delta_events,
                    key=lambda d: datetime.fromisoformat(d["timestamp"]).timestamp() if d.get("timestamp") else 0,
                )

                segments = []
                current_seg = []
                for delta in sorted_deltas:
                    delta_time = (
                        datetime.fromisoformat(delta["timestamp"]).timestamp() * 1000 if delta.get("timestamp") else 0
                    )
                    last_time = (
                        datetime.fromisoformat(current_seg[-1]["timestamp"]).timestamp() * 1000
                        if current_seg and current_seg[-1].get("timestamp")
                        else 0
                    )
                    has_tool_before = any(t > last_time and t < delta_time for t in tool_start_times)
                    if has_tool_before and current_seg:
                        segments.append(current_seg)
                        current_seg = [delta]
                    else:
                        current_seg.append(delta)
                if current_seg:
                    segments.append(current_seg)

                print(f"\n    Text segments (after grouping): {len(segments)}")
                items = []
                for idx, seg in enumerate(segments):
                    ts_val = (
                        datetime.fromisoformat(seg[0]["timestamp"]).timestamp() * 1000 if seg[0].get("timestamp") else 0
                    )
                    items.append(
                        ("text", ts_val, f"text_{idx} (seq={seg[0]['seq']}, len={seg[0].get('content_len', '?')})")
                    )
                for ct in child_tools:
                    se = next((ch for ch in ct["chunks"] if ch["type"] == "start"), None)
                    if se and se.get("timestamp"):
                        ts_val = datetime.fromisoformat(se["timestamp"]).timestamp() * 1000
                        items.append(("tool", ts_val, f"{ct.get('call_name', '?')}"))

                items.sort(key=lambda x: x[1])
                print("\n    Final ordered items (interleaved):")
                for item_type, _ts, desc in items:
                    print(f"      [{item_type:<4}] {desc}")

    await engine.dispose()


asyncio.run(main())
