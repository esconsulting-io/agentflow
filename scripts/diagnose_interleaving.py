"""
Diagnostic script: Verify sub-agent timeline interleaving end-to-end.

Connects directly to the DB, reads conversation_parts, simulates
_build_timeline_from_parts and orderedSubAgentItems to show exactly
what the frontend would render.

Usage:
    cd agentflow
    uv run python scripts/diagnose_interleaving.py [conversation_id]
"""

import asyncio
from collections import defaultdict
import sys

import asyncpg

from framework.database.base import AGENT_TEXT_PART_TYPE

DB_URL = "postgresql://postgres:postgres@localhost:5432/agentflow"
# Also check the tenant DB
TENANT_DB = "postgresql://postgres:postgres@localhost:5432/syncly"


async def run(conversation_id: str | None = None) -> None:
    # Try tenant DB first, fall back to main DB
    for url in [TENANT_DB, DB_URL]:
        try:
            conn = await asyncpg.connect(url)
            # Quick test
            await conn.fetchval("SELECT 1")
            print(f"Connected to: {url}")
            break
        except OSError:
            conn = None
            continue

    if conn is None:
        print("ERROR: Could not connect to any database")
        return

    try:
        # Find the latest conversation with sub-agent parts
        if not conversation_id:
            row = await conn.fetchrow("""
                SELECT DISTINCT cp.conversation_id, c.title, c.updated_at
                FROM conversation_parts cp
                JOIN conversations c ON c.id = cp.conversation_id
                WHERE cp.part_type = 'sub_agent'
                ORDER BY c.updated_at DESC
                LIMIT 1
            """)
            if not row:
                print("No conversations with sub-agent parts found")
                return
            conversation_id = row["conversation_id"]
            print(f"Latest conversation with sub-agent: {conversation_id}")
            print(f"  Title: {row['title']}")
            print(f"  Updated: {row['updated_at']}")
        else:
            print(f"Checking conversation: {conversation_id}")

        # Get all parts
        parts = await conn.fetch(
            """
            SELECT id AS part_id, part_type, seq, content, call_id, parent_call_id,
                   root_call_id, tool_name, status, input_data, output_data,
                   started_at, completed_at
            FROM conversation_parts
            WHERE conversation_id = $1
            ORDER BY seq ASC
        """,
            conversation_id,
        )

        print(f"\n{'=' * 100}")
        print(f"RAW CONVERSATION PARTS ({len(parts)} total)")
        print(f"{'=' * 100}")
        print(
            f"{'seq':>5} | {'type':<10} | {'call_id':<28} | "
            f"{'parent_call_id':<28} | {'tool_name':<20} | "
            f"{'status':<10} | content_preview"
        )
        print("-" * 140)

        for p in parts:
            cid = (p["call_id"] or "")[:28]
            pcid = (p["parent_call_id"] or "NULL")[:28]
            tname = (p["tool_name"] or "")[:20]
            status = (p["status"] or "")[:10]
            content = (p["content"] or "")[:60].replace("\n", " ")
            print(
                f"{p['seq']:>5} | {p['part_type']:<10} | {cid:<28} | "
                f"{pcid:<28} | {tname:<20} | {status:<10} | {content}"
            )

        # Group by parent_call_id
        root_parts = []
        children_by_parent = defaultdict(list)
        for p in parts:
            if p["parent_call_id"] is None:
                root_parts.append(p)
            else:
                children_by_parent[p["parent_call_id"]].append(p)

        print(f"\n{'=' * 100}")
        print("HIERARCHY ANALYSIS")
        print(f"{'=' * 100}")
        print(f"Root parts: {len(root_parts)}")
        for p in root_parts:
            print(f"  seq={p['seq']:>4} {p['part_type']:<10} call_id={p['call_id'][:20] if p['call_id'] else 'NULL'}")

        print(f"\nChildren groups ({len(children_by_parent)}):")
        for parent_id, children in children_by_parent.items():
            pid_short = parent_id[:24] if parent_id else "NULL"
            print(f"\n  parent_call_id={pid_short}:")
            for c in children:
                content_preview = (c["content"] or "")[:50].replace("\n", " ")
                call_id_short = c["call_id"][:20] if c["call_id"] else "NULL"
                tool = c["tool_name"] or ""
                print(
                    f"    seq={c['seq']:>4} {c['part_type']:<10} "
                    f"call_id={call_id_short:<22} "
                    f"tool={tool:<15} {content_preview}"
                )

        # Simulate _build_timeline_from_parts
        print(f"\n{'=' * 100}")
        print("SIMULATED _build_timeline_from_parts (UNIFIED EVENTS)")
        print(f"{'=' * 100}")

        # Find agent turns
        turns = []
        current_turn = []
        for p in root_parts:
            if p["part_type"] == "user":
                if current_turn:
                    turns.append(current_turn)
                current_turn = [p]
            else:
                current_turn.append(p)
        if current_turn:
            turns.append(current_turn)

        for turn_idx, turn_parts in enumerate(turns):
            user_part = turn_parts[0] if turn_parts and turn_parts[0]["part_type"] == "user" else None
            agent_parts = [p for p in turn_parts if p["part_type"] == AGENT_TEXT_PART_TYPE]

            if user_part:
                print(f"\n--- Turn {turn_idx}: User = {(user_part['content'] or '')[:60]}...")

            if not agent_parts:
                print("  (no agent parts in this turn)")
                continue

            root_call_id = agent_parts[0]["call_id"]
            exec_parts = [
                p
                for p in children_by_parent.get(root_call_id, [])
                if p["part_type"] in ("tool_request", "sub_agent_request")
            ]

            unified_events = []

            # Agent start
            if root_call_id:
                unified_events.append(
                    {
                        "type": "start",
                        "call_id": root_call_id,
                        "parent_call_id": None,
                        "call_type": "agent",
                        "seq": max(agent_parts[0]["seq"] - 1, 0),
                        "label": "MAIN_START",
                    }
                )

            # Agent text deltas
            for ap in agent_parts:
                if ap["content"]:
                    unified_events.append(
                        {
                            "type": "delta",
                            "call_id": root_call_id,
                            "parent_call_id": None,
                            "call_type": "agent",
                            "seq": ap["seq"],
                            "content_len": len(ap["content"]),
                            "label": f"MAIN_DELTA({ap['content'][:30]}...)",
                        }
                    )

            # Tool/sub-agent events (recursive)
            def build_tool_events(ep, depth=0):
                events = []
                ep_call_id = ep["call_id"]
                ep_parent = ep["parent_call_id"]
                ep_type = ep["part_type"]

                events.append(
                    {
                        "type": "start",
                        "call_id": ep_call_id,
                        "parent_call_id": ep_parent,
                        "call_type": ep_type,
                        "call_name": ep["tool_name"],
                        "seq": ep["seq"],
                        "label": f"{'  ' * depth}{ep_type.upper()}_START({ep['tool_name']})",
                    }
                )

                # Children of this execution
                if ep_call_id in children_by_parent:
                    for child in children_by_parent[ep_call_id]:
                        if child["part_type"] == AGENT_TEXT_PART_TYPE and child["content"]:
                            events.append(
                                {
                                    "type": "delta",
                                    "call_id": ep_call_id,
                                    "parent_call_id": ep_parent,
                                    "call_type": ep_type,
                                    "call_name": ep["tool_name"],
                                    "seq": child["seq"],
                                    "content_len": len(child["content"]),
                                    "label": f"{'  ' * depth}{ep_type.upper()}_DELTA({child['content'][:30]}...)",
                                }
                            )
                        elif child["part_type"] in ("tool_request", "sub_agent_request"):
                            events.extend(build_tool_events(child, depth + 1))

                # End event
                if ep["status"] == "completed":
                    events.append(
                        {
                            "type": "end",
                            "call_id": ep_call_id,
                            "parent_call_id": ep_parent,
                            "call_type": ep_type,
                            "call_name": ep["tool_name"],
                            "seq": ep["seq"],
                            "label": f"{'  ' * depth}{ep_type.upper()}_END({ep['tool_name']})",
                        }
                    )

                return events

            for ep in exec_parts:
                unified_events.extend(build_tool_events(ep))

            # Agent end
            if root_call_id:
                unified_events.append(
                    {
                        "type": "end",
                        "call_id": root_call_id,
                        "parent_call_id": None,
                        "call_type": "agent",
                        "seq": agent_parts[-1]["seq"],
                        "label": "MAIN_END",
                    }
                )

            # Sort by seq (matching backend logic)
            unified_events.sort(key=lambda e: (e["seq"], 0 if e["type"] == "start" else 1))

            print(f"\n  Unified events ({len(unified_events)}) sorted by seq:")
            for i, ev in enumerate(unified_events):
                cid_short = ev["call_id"][-12:] if ev["call_id"] else "NULL"
                pcid_short = (ev["parent_call_id"] or "NULL")[-12:]
                extra = f" content_len={ev.get('content_len', '')}" if "content_len" in ev else ""
                print(
                    f"    {i:>3}. seq={ev['seq']:>4} {ev['type']:<6} call_type={ev.get('call_type', ''):<10} "
                    f"call_id=...{cid_short:<14} parent=...{pcid_short:<14}{extra}"
                )
                print(f"         → {ev['label']}")

            # Simulate processTimelineEvents
            print("\n  --- Frontend processTimelineEvents ---")
            containers = {}
            root_containers = []
            for ev in unified_events:
                cid = ev["call_id"]
                if cid not in containers:
                    containers[cid] = {
                        "call_id": cid,
                        "parent_call_id": ev["parent_call_id"],
                        "call_type": ev.get("call_type", "agent"),
                        "call_name": ev.get("call_name", ""),
                        "chunks": [],
                        "children": [],
                    }
                    if not ev["parent_call_id"]:
                        root_containers.append(containers[cid])
                containers[cid]["chunks"].append(ev)

            # Link children
            for c in containers.values():
                if c["parent_call_id"] and c["parent_call_id"] in containers:
                    parent = containers[c["parent_call_id"]]
                    if c not in parent["children"]:
                        parent["children"].append(c)

            print(f"  Containers: {len(containers)}")
            for cid, c in containers.items():
                cid_short = cid[-16:]
                parent_short = (c["parent_call_id"] or "NULL")[-16:]
                chunk_types = [ch["type"] for ch in c["chunks"]]
                child_names = [ch["call_name"] or ch["call_id"][-8:] for ch in c["children"]]
                print(
                    f"    ...{cid_short}: type={c['call_type']:<10} parent=...{parent_short:<16} "
                    f"chunks={chunk_types} children={child_names}"
                )

            # Simulate orderedSubAgentItems for each sub-agent container
            for cid, c in containers.items():
                if c["call_type"] != "sub_agent":
                    continue

                print(f"\n  --- orderedSubAgentItems for {c['call_name']} (call_id=...{cid[-12:]}) ---")

                # Determine base (subAgentContentContainer logic)
                base = c
                same_name_child = None
                for child in c["children"]:
                    if child["call_type"] == "sub_agent" and child.get("call_name") == c.get("call_name"):
                        same_name_child = child
                        break
                if same_name_child:
                    base = same_name_child
                    print(f"  Using same-name child as base: ...{base['call_id'][-12:]}")
                else:
                    print("  Using container itself as base")

                # Collect all scoped events
                all_scoped = list(base["chunks"])
                for child in base["children"]:
                    all_scoped.extend(child["chunks"])

                # Sort by seq
                all_scoped.sort(key=lambda e: e["seq"])

                print(f"  All scoped events ({len(all_scoped)}) sorted by seq:")
                for i, ev in enumerate(all_scoped):
                    ecid = ev["call_id"][-12:] if ev["call_id"] else "NULL"
                    epcid = (ev["parent_call_id"] or "NULL")[-12:]
                    match_delta = ev["type"] == "delta" and ev["call_id"] == base["call_id"]
                    match_start = ev["type"] == "start" and ev.get("parent_call_id") == base["call_id"]
                    marker = ""
                    if match_delta:
                        marker = " ← DELTA (matches base)"
                    elif match_start:
                        marker = " ← CHILD START (splits segment)"
                    print(f"    {i:>3}. seq={ev['seq']:>4} {ev['type']:<6} call_id=...{ecid} parent=...{epcid}{marker}")

                # Group consecutive deltas
                segments = []
                current_segment = []
                for ev in all_scoped:
                    if ev["type"] == "delta" and ev["call_id"] == base["call_id"]:
                        current_segment.append(ev)
                    elif ev["type"] == "start" and ev.get("parent_call_id") == base["call_id"] and current_segment:
                        segments.append(list(current_segment))
                        current_segment = []
                if current_segment:
                    segments.append(current_segment)

                print(f"\n  Text segments: {len(segments)}")
                for i, seg in enumerate(segments):
                    total_len = sum(s.get("content_len", 0) for s in seg)
                    print(
                        f"    Segment {i}: {len(seg)} events, "
                        f"seq range [{seg[0]['seq']}-{seg[-1]['seq']}], "
                        f"total_content_len={total_len}"
                    )

                # Build final items
                items = []
                for i, seg in enumerate(segments):
                    items.append({"type": "text", "seq": seg[0]["seq"], "id": f"text_{i}"})
                for child in base["children"]:
                    items.append(
                        {
                            "type": "container",
                            "seq": child["chunks"][0]["seq"],
                            "id": child["call_name"] or child["call_id"][-8:],
                        }
                    )

                items.sort(key=lambda x: x["seq"])

                print(f"\n  Final ordered items ({len(items)}):")
                for i, item in enumerate(items):
                    print(f"    {i:>3}. seq={item['seq']:>4} {item['type']:<12} {item['id']}")

                has_text = any(it["type"] == "text" for it in items)
                print(f"\n  hasSubAgentDeltaResults = {has_text}")
                if not has_text:
                    print(
                        "  *** WARNING: No text items! Fallback result will be shown (all text concatenated at end) ***"
                    )
                else:
                    print("  ✓ Text items found - interleaved rendering will be used")

    finally:
        await conn.close()


if __name__ == "__main__":
    conv_id = sys.argv[1] if len(sys.argv) > 1 else None
    asyncio.run(run(conv_id))
