"""
Source derivation helpers.

Goal: provide a single, shared implementation for deriving a compact, UI-friendly
`sources` payload from persisted tool call outputs (using display_metadata.source_type
when available, with conservative fallbacks).
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote, urlparse


def normalize_tool_calls(tool_calls: list[Any]) -> list[dict[str, Any]]:
    """
    Normalize tool call records (dicts or tool-call-like objects) to a minimal shape:

      { tool_name: str, output: dict|None, display_metadata: dict|None }

    This keeps downstream derivation logic simple and avoids duplicating attribute/dict handling.
    """
    normalized: list[dict[str, Any]] = []
    for tc in tool_calls or []:
        if isinstance(tc, dict):
            tool_name = tc.get("tool_name")
            output = tc.get("output") or tc.get("output_data")
            display_metadata = tc.get("display_metadata")
        else:
            tool_name = getattr(tc, "tool_name", None)
            output = getattr(tc, "output_data", None)
            display_metadata = getattr(tc, "display_metadata", None)
        normalized.append(
            {
                "tool_name": tool_name,
                "output": output,
                "display_metadata": display_metadata,
            }
        )
    return normalized


def derive_sources_from_tool_calls(tool_calls_for_message: list[dict[str, Any]]) -> dict[str, Any]:
    """
    Derive a compact Sources payload from tool call outputs.

    The output matches the frontend `sources` expectations and is safe to persist:
      - minimal fields
      - stable identifiers
      - deduplicated lists
    """

    def _compact_email(e: Any) -> dict[str, Any] | None:
        if not isinstance(e, dict):
            return None
        return {
            "id": e.get("id") or e.get("messageId") or e.get("message_id"),
            "threadId": e.get("threadId") or e.get("thread_id"),
            "messageId": e.get("messageId") or e.get("message_id"),
            "subject": e.get("subject"),
            "from": e.get("from"),
            "to": e.get("to"),
            "cc": e.get("cc"),
            "messageTimestamp": e.get("messageTimestamp") or e.get("timestamp") or e.get("date"),
            "snippet": e.get("snippet"),
            "direction": e.get("direction"),
            "sourceRecordId": e.get("sourceRecordId"),
        }

    def _is_sfdc_id(value: Any) -> bool:
        if not isinstance(value, str):
            return False
        s = value.strip()
        return bool(s) and s.isalnum() and len(s) in (15, 18)

    def _compact_salesforce_record(
        record_type: str,
        record_id: Any,
        *,
        name: Any = None,
        url: Any = None,
        record_url: Any = None,
    ) -> dict[str, Any] | None:
        """
        Compact a Salesforce record for sources payload.
        
        Now accepts ANY record type (custom objects, etc.) as long as the ID is valid.
        Passes through record_url/url if provided.
        """
        rid = str(record_id).strip() if _is_sfdc_id(record_id) else ""
        if not rid:
            return None
        rt = str(record_type or "").strip().lower()
        if not rt:
            return None
        
        out: dict[str, Any] = {"type": rt, "id": rid}
        
        if isinstance(name, str) and name.strip():
            out["name"] = name.strip()
        
        # Pass through record_url if provided (canonical)
        if isinstance(record_url, str) and record_url.strip():
            out["record_url"] = record_url.strip()
        
        # Pass through url if provided (backward-compat alias)
        if isinstance(url, str) and url.strip():
            out["url"] = url.strip()
        
        return out

    def _normalize_text(value: Any) -> str | None:
        if not isinstance(value, str):
            return None
        text = value.strip()
        return text or None

    def _source_name_from_url(url: str) -> str | None:
        try:
            hostname = (urlparse(url).hostname or "").strip().lower()
            if not hostname:
                return None
            if hostname.startswith("www."):
                hostname = hostname[4:]
            return hostname
        except Exception:
            return None

    def _favicon_for_url(url: str) -> str | None:
        if not isinstance(url, str) or not url.strip():
            return None
        return f"https://www.google.com/s2/favicons?sz=32&domain_url={quote(url.strip(), safe='')}"

    def _compact_web_source(
        *,
        url: Any,
        title: Any = None,
        snippet: Any = None,
        description: Any = None,
        source_name: Any = None,
        favicon: Any = None,
    ) -> dict[str, Any] | None:
        normalized_url = _normalize_text(url)
        if not normalized_url:
            return None

        normalized_title = _normalize_text(title)
        normalized_snippet = _normalize_text(snippet)
        normalized_description = _normalize_text(description) or normalized_snippet
        normalized_source_name = _normalize_text(source_name) or _source_name_from_url(normalized_url)
        normalized_favicon = _normalize_text(favicon) or _favicon_for_url(normalized_url)

        return {
            "url": normalized_url,
            "title": normalized_title,
            "snippet": normalized_snippet,
            "description": normalized_description,
            "source_name": normalized_source_name,
            "favicon": normalized_favicon,
        }

    sources: dict[str, Any] = {
        "web": [],
        "knowledge": None,
        "emails": [],
        "meetings": [],
        "files": [],
        "salesforce": [],
    }

    EMAIL_TOOLS = {"emails", "email_threads"}
    MEETING_TOOLS = {"meetings", "search_meetings"}
    WEB_TOOLS = {"search_web"}

    for tc in tool_calls_for_message:
        tool_name = str(tc.get("tool_name") or "").lower()
        output = tc.get("output")
        if not isinstance(output, dict):
            continue

        dm = tc.get("display_metadata") or {}
        declared_source_type = (dm.get("source_type") or "").lower() if isinstance(dm, dict) else ""

        # --- Knowledge ---
        kb_results = output.get("results")
        if isinstance(kb_results, list) and kb_results:
            is_kb_output = any(
                isinstance(r, dict)
                and isinstance(r.get("chunk"), dict)
                and r.get("chunk", {}).get("source_file")
                for r in kb_results
            )
            if is_kb_output and not isinstance(sources.get("knowledge"), dict):
                md = output.get("search_metadata") if isinstance(output.get("search_metadata"), dict) else {}
                sources["knowledge"] = {
                    "results": kb_results,
                    "search_metadata": md,
                    "knowledge_bases_searched": md.get("knowledge_bases_searched", []) if md else [],
                }

        # --- Emails ---
        is_email_tool = (
            declared_source_type == "emails"
            or tool_name in EMAIL_TOOLS
            or "fetchEmails" in output
            or "fetchRecordThreads" in output
        )
        if is_email_tool:
            emails_raw = output.get("fetchEmails")
            if isinstance(emails_raw, list):
                for e in emails_raw[:25]:
                    compact = _compact_email(e)
                    if compact:
                        sources["emails"].append(compact)

            threads = output.get("fetchRecordThreads")
            if isinstance(threads, list):
                for t in threads[:10]:
                    if not isinstance(t, dict):
                        continue
                    emails_in_thread = t.get("emails")
                    if isinstance(emails_in_thread, list) and emails_in_thread:
                        compact_thread = [
                            ce for ce in (_compact_email(e) for e in emails_in_thread[:25]) if ce
                        ]
                        if compact_thread:
                            sources["emails"].append(compact_thread)

        # --- Meetings ---
        is_meeting_tool = (
            declared_source_type == "meetings"
            or tool_name in MEETING_TOOLS
            or "meetings" in output
            or "meeting" in output
        )
        if is_meeting_tool:
            meetings_list = output.get("meetings")
            if isinstance(meetings_list, list):
                for m in meetings_list[:20]:
                    if isinstance(m, dict) and m.get("uuid"):
                        sources["meetings"].append(m)

            meeting_obj = output.get("meeting")
            if isinstance(meeting_obj, dict) and meeting_obj.get("uuid"):
                sources["meetings"].append(
                    {
                        "uuid": meeting_obj.get("uuid"),
                        "name": meeting_obj.get("name"),
                        "startDateTime": meeting_obj.get("startDateTime"),
                        "endDateTime": meeting_obj.get("endDateTime"),
                        "attendees": meeting_obj.get("attendees"),
                        "description": meeting_obj.get("description") or meeting_obj.get("meetingGoal"),
                        "timezone": meeting_obj.get("timezone"),
                    }
                )

        # --- Web ---
        is_web_tool = (
            declared_source_type == "web"
            or tool_name in WEB_TOOLS
            or isinstance(output.get("search_metadata"), dict)
            or "citations" in output
        )
        if is_web_tool:
            search_md = output.get("search_metadata")
            if isinstance(search_md, dict):
                citations = search_md.get("citations")
                if isinstance(citations, list):
                    for u in citations[:10]:
                        if isinstance(u, str) and u:
                            compact = _compact_web_source(url=u)
                            if compact:
                                sources["web"].append(compact)

            results = output.get("results")
            if isinstance(results, list):
                for r in results[:10]:
                    if not isinstance(r, dict):
                        continue
                    rmd = r.get("metadata")
                    if not isinstance(rmd, dict):
                        continue
                    url = rmd.get("source_url")
                    if isinstance(url, str) and url:
                        result_metadata = (
                            rmd.get("search_result") if isinstance(rmd.get("search_result"), dict) else {}
                        )
                        compact = _compact_web_source(
                            url=url,
                            title=rmd.get("source_title") or result_metadata.get("title"),
                            snippet=result_metadata.get("snippet"),
                            description=rmd.get("source_description")
                            or result_metadata.get("description")
                            or result_metadata.get("snippet"),
                            source_name=rmd.get("source_name")
                            or result_metadata.get("source_name")
                            or result_metadata.get("site_name"),
                            favicon=rmd.get("source_favicon")
                            or result_metadata.get("favicon")
                            or result_metadata.get("favicon_url"),
                        )
                        if compact:
                            sources["web"].append(compact)

            for key in ("citations", "sources"):
                val = output.get(key)
                if isinstance(val, list):
                    for item in val[:10]:
                        if isinstance(item, str) and item.startswith("http"):
                            compact = _compact_web_source(url=item)
                            if compact:
                                sources["web"].append(compact)
                        elif isinstance(item, dict) and isinstance(item.get("url"), str):
                            compact = _compact_web_source(
                                url=item.get("url"),
                                title=item.get("title"),
                                snippet=item.get("snippet"),
                                description=item.get("description"),
                                source_name=item.get("source_name") or item.get("site_name"),
                                favicon=item.get("favicon") or item.get("favicon_url"),
                            )
                            if compact:
                                sources["web"].append(compact)

        # --- Salesforce ---
        # Heuristic extraction from tool outputs containing Salesforce record IDs.
        if isinstance(sources.get("salesforce"), list):
            # Common GraphQL shape: {"accounts":[{"id","name"}]}
            accs = output.get("accounts")
            if isinstance(accs, list):
                for a in accs[:50]:
                    if not isinstance(a, dict):
                        continue
                    compact = _compact_salesforce_record(
                        "account",
                        a.get("id") or a.get("Id"),
                        name=a.get("name") or a.get("Name"),
                        url=a.get("url"),
                        record_url=a.get("record_url"),
                    )
                    if compact:
                        sources["salesforce"].append(compact)

            # Common summary shape: {"account_id": "...", "account_name": "..."}
            if _is_sfdc_id(output.get("account_id")):
                compact = _compact_salesforce_record(
                    "account",
                    output.get("account_id"),
                    name=output.get("account_name"),
                    url=output.get("url"),
                    record_url=output.get("record_url"),
                )
                if compact:
                    sources["salesforce"].append(compact)

            # Generic note/result shape: {"record_id": "...", "object_type": "..."}
            if _is_sfdc_id(output.get("record_id")) and isinstance(output.get("object_type"), str):
                compact = _compact_salesforce_record(
                    output.get("object_type"),
                    output.get("record_id"),
                    name=output.get("record_name"),
                    url=output.get("url"),
                    record_url=output.get("record_url"),
                )
                if compact:
                    sources["salesforce"].append(compact)

            # Sectioned summary shape: {"sections":[{"type":"top_accounts|opportunities","data":[{Id,Name,...}]}]}
            sections = output.get("sections")
            if isinstance(sections, list):
                for sec in sections[:25]:
                    if not isinstance(sec, dict):
                        continue
                    stype = str(sec.get("type") or "").strip().lower()
                    if stype in ("top_accounts", "new_accounts", "accounts"):
                        record_type = "account"
                    elif stype in ("opportunities", "open_opportunities"):
                        record_type = "opportunity"
                    elif stype in ("contacts",):
                        record_type = "contact"
                    else:
                        # Allow other section types through (custom objects, etc.)
                        # Try to infer record_type from stype
                        record_type = stype.rstrip('s')  # "custom_objects" -> "custom_object"
                        if not record_type:
                            continue

                    data = sec.get("data")
                    if not isinstance(data, list):
                        continue
                    for r in data[:50]:
                        if not isinstance(r, dict):
                            continue
                        compact = _compact_salesforce_record(
                            record_type,
                            r.get("Id") or r.get("id"),
                            name=r.get("Name") or r.get("name"),
                            url=r.get("url"),
                            record_url=r.get("record_url"),
                        )
                        if compact:
                            sources["salesforce"].append(compact)

    def _dedupe_by(items: list[Any], key_fn) -> list[Any]:
        seen = set()
        out: list[Any] = []
        for it in items:
            k = key_fn(it)
            if not k or k in seen:
                continue
            seen.add(k)
            out.append(it)
        return out

    web_by_url: dict[str, dict[str, Any]] = {}
    web_order: list[str] = []
    for web_item in sources["web"]:
        if not isinstance(web_item, dict):
            continue
        web_url = _normalize_text(web_item.get("url"))
        if not web_url:
            continue
        if web_url not in web_by_url:
            web_by_url[web_url] = {"url": web_url}
            web_order.append(web_url)
        existing = web_by_url[web_url]
        for field in ("title", "snippet", "description", "source_name", "favicon"):
            if not existing.get(field):
                value = _normalize_text(web_item.get(field))
                if value:
                    existing[field] = value
    sources["web"] = [web_by_url[url] for url in web_order]
    sources["meetings"] = _dedupe_by(
        [m for m in sources["meetings"] if isinstance(m, dict) and m.get("uuid")],
        lambda m: m.get("uuid"),
    )
    sources["salesforce"] = _dedupe_by(
        [s for s in sources.get("salesforce", []) if isinstance(s, dict) and s.get("type") and s.get("id")],
        lambda s: f"{s.get('type')}:{s.get('id')}",
    )

    deduped_emails: list[Any] = []
    seen_email_keys: set[str] = set()
    for e in sources["emails"]:
        if isinstance(e, list):
            ids = [str(x.get("id") or "") for x in e if isinstance(x, dict)]
            key = "thread:" + ",".join([i for i in ids if i])
            if key == "thread:" or key in seen_email_keys:
                continue
            seen_email_keys.add(key)
            deduped_emails.append(e)
        elif isinstance(e, dict):
            key = str(e.get("id") or e.get("messageId") or "")
            if not key or key in seen_email_keys:
                continue
            seen_email_keys.add(key)
            deduped_emails.append(e)
    sources["emails"] = deduped_emails

    has_any = any(
        [
            bool(sources.get("web")),
            bool(sources.get("emails")),
            bool(sources.get("meetings")),
            bool(sources.get("files")),
            bool(sources.get("salesforce")),
            isinstance(sources.get("knowledge"), dict),
        ]
    )
    return sources if has_any else {}


def merge_sources(base: Any, derived: Any) -> Any:
    """
    Merge two sources payloads (sidebar shape). Keep base keys, append derived lists with dedupe.

    This intentionally only merges known list keys + knowledge. Any other base keys (e.g. salesforce)
    are preserved unchanged.
    """
    if not isinstance(base, dict):
        base = {}
    if not isinstance(derived, dict) or not derived:
        return base

    merged: dict[str, Any] = dict(base)

    def _merge_list(key: str, id_key: str) -> None:
        a = merged.get(key)
        b = derived.get(key)
        if not isinstance(a, list):
            a = []
        if not isinstance(b, list):
            b = []
        seen = set()
        out: list[Any] = []
        for it in a + b:
            if isinstance(it, dict):
                k = it.get(id_key)
                if not k or k in seen:
                    continue
                seen.add(k)
                out.append(it)
            elif isinstance(it, list) and key == "emails":
                ids = [str(x.get("id") or "") for x in it if isinstance(x, dict)]
                k = "thread:" + ",".join([i for i in ids if i])
                if k == "thread:" or k in seen:
                    continue
                seen.add(k)
                out.append(it)
        if out:
            merged[key] = out

    _merge_list("web", "url")
    _merge_list("meetings", "uuid")
    _merge_list("files", "file_id")
    _merge_list("emails", "id")
    _merge_list("salesforce", "id")

    if not isinstance(merged.get("knowledge"), dict) and isinstance(derived.get("knowledge"), dict):
        merged["knowledge"] = derived["knowledge"]

    return merged

