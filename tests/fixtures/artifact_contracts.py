"""Shared artifact contract fixtures used by preview and endpoint tests."""

from __future__ import annotations

import json

from agentflow_core.core_paths import BUNDLED_ROOT

MINIMAL_CONTENT_BY_TYPE: dict[str, dict] = {
    **{
        example.parent.name: json.loads(example.read_text(encoding="utf-8"))
        for example in (BUNDLED_ROOT / "artifacts").glob("*/EXAMPLE.json")
    },
    "draft_agent": {"definition": {"name": "AccountReviewer", "description": "Review account evidence."}},
    "draft_guardrail": {
        "definition": {
            "name": "Evidence check",
            "description": "Check claims.",
            "policy": "Require evidence.",
            "model": "openai/gpt-5.4-mini",
            "stage": "response",
            "execution_mode": "blocking",
            "replacement_message": "Provide evidence.",
        }
    },
    "draft_knowledge_base": {
        "definition": {
            "name": "Product docs",
            "description": "Published documentation.",
            "source": {"type": "website", "url": "https://example.com/docs"},
        }
    },
    "saved_file": {
        "file_id": "file-123",
        "name": "Evidence.pdf",
        "content_type": "application/pdf",
        "size": 1942,
    },
    "generated_image": {
        "title": "Mountain landscape",
        "width": 1024,
        "height": 1024,
        "model": "openai/gpt-image-2.6-flare",
        "image_file_id": "image-file-1",
        "filename": "landscape.png",
        "content_type": "image/png",
    },
    "draft_slack_message": {"channel": "#general", "text": "hello"},
    "evaluation_results": {"run_id": "eval_run_1"},
    "draft_linear_issue": {"version": 1, "title": "Investigate churn risk"},
    "runtime_result": {"language": "javascript", "status": "success", "execution_time": 0.1, "result": 0},
    "deck": {"title": "Quarterly review", "document": {"slides": [{"id": "cover", "title": "Quarterly review"}]}},
    "draft_email": {"to": "alice@example.com", "subject": "Hello", "body": "Hi there"},
    "draft_skill": {
        "name": "customer-communications",
        "description": "Draft clear customer communications.",
        "body": "Use this skill when drafting customer communications.",
        "tags": [],
        "files": {},
    },
    "draft_tool": {
        "name": "lookup_account",
        "description": "Return a compact account handoff.",
        "function_code": (
            "/**\n"
            " * @description Return account details.\n"
            " * @param account_name - Account name.\n"
            " */\n"
            "export function lookup_account(account_name) {\n"
            "  return { account_name };\n"
            "}\n"
        ),
        "args_schema": {
            "type": "object",
            "properties": {"account_name": {"type": "string"}},
            "required": ["account_name"],
        },
        "tags": [],
        "group": "General",
        "approval_required": False,
        "export_name": "lookup_account",
    },
    "draft_artifact_renderer": {
        "mdx": {
            "catalog_id": "basic",
            "source": (
                "@surface account-snapshot catalog=basic\n\n"
                "@root\n"
                '<Column id="root">\n'
                '  <Text id="renewal_value">{{/renewal_value}}</Text>\n'
                "</Column>"
            ),
        },
        "example_data": {"renewal_value": 240000},
    },
    "draft_task": {"name": "Follow up"},
    "crm_batch_result": {
        "operation": "update",
        "object_type": "contacts",
        "summary": {"requested": 1, "succeeded": 1, "failed": 0},
        "results": [{"index": 0, "ok": True, "id": "contact-123", "name": "Maria Chen"}],
    },
    "draft_plan": {
        "version": 1,
        "title": "My plan",
        "steps": [{"id": "step_1", "content": "step 1", "status": "pending", "order": 0}],
    },
    "spreadsheet": {"title": "Workbook", "sheets": [{"name": "Sheet1", "cells": {"A1": {"value": 1}}}]},
    "report": {"title": "Report title", "content": "# heading"},
    "account_summary": {"account_name": "Acme", "summary": "..."},
    "account_health": {"risk_level": "low", "health_score": 80},
    "company_news": {"company_name": "Acme", "summary": "news"},
    "churn_likelihood": {"risk_band": "low", "churn_score": 12},
    "calendar": {"meetings": []},
    "records_table": {"object_type": "accounts", "records": []},
    "warehouse_query_result": {
        "records": [{"account": "Acme", "amount": 42}],
        "fields": ["account", "amount"],
        "columns": [
            {
                "name": "account",
                "type": "TEXT",
                "type_family": "string",
                "nullable": True,
                "precision": None,
                "scale": None,
            },
            {
                "name": "amount",
                "type": "FIXED",
                "type_family": "numeric",
                "nullable": True,
                "precision": 18,
                "scale": 0,
            },
        ],
    },
    "code_execution_result": {
        "language": "python",
        "status": "success",
        "code": "print('hello')\nresult = 1",
        "result": 1,
        "error": None,
        "stdout": "hello\n",
        "stdout_truncated": False,
        "stdout_char_limit": 100_000,
        "execution_time": 0.12,
        "dataset": None,
    },
    "model_council": {"question": "Should we?", "cast": [], "turns": []},
    "html_canvas": {"title": "HTML Canvas", "html": "<!doctype html><html><body><main>Canvas</main></body></html>"},
    "motion_html_canvas": {
        "title": "Motion Canvas",
        "html": (
            "<!doctype html><html><body><main data-motion-canvas>"
            '<section class="motion-frame" data-duration="5">Frame</section>'
            "</main></body></html>"
        ),
        "duration_seconds": 5,
        "aspect_ratio": "16:9",
        "frame_count": 1,
    },
    "magazine": {"title": "Quarterly Magazine", "html": "<!doctype html><html><body>Highlights</body></html>"},
    "podcast_episode": {
        "title": "Renewal Briefing",
        "description": "A short account recap.",
        "hosts": ["Maya", "Noah"],
        "script": [{"speaker": "A", "speaker_name": "Maya", "text": "Here is the setup."}],
        "audio_file_id": "file-podcast",
        "audio_filename": "Renewal-Briefing.mp3",
        "audio_content_type": "audio/mpeg",
        "duration_seconds": 120,
        "size_bytes": 2048,
    },
    "slack_channel_history": {"messages": []},
    "slack_thread_history": {"messages": []},
    "account_activity_timeline": {"items": [], "total": 0},
    "contact_activity_timeline": {"items": [], "total": 0},
    "opportunity_activity_timeline": {"items": [], "total": 0},
    "tasks_table": {"taskUuids": ["t-1"], "title": "My tasks"},
}


__all__ = ["MINIMAL_CONTENT_BY_TYPE"]

# Complete saved inline visuals used by shared preview/response contract cases.
MINIMAL_CONTENT_BY_TYPE.update(
    {
        "table": {
            "row_key": "name",
            "columns": [{"key": "name", "label": "Name"}, {"key": "count", "label": "Count"}],
            "dataset": {
                "rows": [{"name": "A", "count": 3}],
                "columns": [{"name": "name", "type_family": None}, {"name": "count", "type_family": None}],
                "total_rows": 1,
                "truncated": False,
            },
        },
        "metric": {
            "field": "value",
            "aggregate": "sum",
            "label": "Total",
            "dataset": {
                "rows": [{"value": 3}],
                "columns": [{"name": "value", "type_family": None}],
                "total_rows": 1,
                "truncated": False,
            },
        },
        "chart": {
            "kind": "combo",
            "title": "Revenue and target",
            "categories": ["Jan", "Feb"],
            "series": [
                {"name": "Revenue", "type": "bar", "data": [10, 12]},
                {"name": "Target", "type": "line", "data": [11, 11]},
            ],
        },
        "sparkline": {"values": [3, 5, 4, 7]},
        "timeline": {"items": [{"title": "Release", "date": "2026-11-06", "status": "completed"}]},
        "map": {
            "schema_version": 2,
            "title": "Supplied coordinates",
            "datasets": {
                "places": {
                    "rows": [{"id": "origin", "name": "Origin", "lat": 0, "lng": 0}],
                    "columns": [{"name": key, "type_family": None} for key in ("id", "name", "lat", "lng")],
                    "total_rows": 1,
                    "truncated": False,
                }
            },
            "layers": [
                {
                    "id": "places",
                    "label": "Places",
                    "kind": "points",
                    "dataset": "places",
                    "id_key": "id",
                    "label_key": "name",
                    "lat_key": "lat",
                    "lng_key": "lng",
                    "color": {"kind": "constant"},
                }
            ],
        },
        "quiz": {"questions": [{"question": "Which is larger?", "options": ["2", "3"], "correct": 1}]},
        "kpi_card": {"kpis": [{"title": "Orders", "value": 42, "unit": "orders"}]},
        "word_cloud": {"words": [{"text": "Reliable", "weight": 3}]},
        "youtube_video": {"videoId": "dQw4w9WgXcQ"},
    }
)
