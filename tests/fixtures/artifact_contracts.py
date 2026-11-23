"""Shared artifact contract fixtures used by preview and endpoint tests."""

from __future__ import annotations

MINIMAL_CONTENT_BY_TYPE: dict[str, dict] = {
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
        "model": "openai/gpt-image-1.5",
        "image_file_id": "image-file-1",
        "filename": "landscape.png",
        "content_type": "image/png",
    },
    "draft_slack_message": {"channel": "#general", "text": "hello"},
    "draft_linear_issue": {"version": 1, "title": "Investigate churn risk"},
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
        "sandbox_mode": "deno",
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
    "python_execution_result": {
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
    "model_election": {
        "question": "Which path should win?",
        "ballot_type": "single_choice",
        "options": ["Ship", "Wait"],
        "cast": [],
        "turns": [],
        "votes": [],
        "tally": {"winners": ["Ship"], "cast_ballots": 1},
    },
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
        "line_chart": {
            "title": "Revenue",
            "label_key": "period",
            "series": [{"key": "revenue", "label": "Revenue"}],
            "dataset": {
                "rows": [{"period": "Jan", "revenue": 10}, {"period": "Feb", "revenue": 12}],
                "columns": [{"name": "period", "type_family": None}, {"name": "revenue", "type_family": None}],
                "total_rows": 2,
                "truncated": False,
            },
        },
        "bar_chart": {
            "label_key": "category",
            "series": [{"key": "count", "label": "Count"}],
            "dataset": {
                "rows": [{"category": "A", "count": 3}],
                "columns": [{"name": "category", "type_family": None}, {"name": "count", "type_family": None}],
                "total_rows": 1,
                "truncated": False,
            },
        },
        "donut_chart": {
            "label_key": "category",
            "series": [{"key": "count", "label": "Count"}],
            "dataset": {
                "rows": [{"category": "A", "count": 3}],
                "columns": [{"name": "category", "type_family": None}, {"name": "count", "type_family": None}],
                "total_rows": 1,
                "truncated": False,
            },
        },
        "scatter_chart": {
            "label_key": "x",
            "series": [{"key": "y", "label": "Value"}],
            "dataset": {
                "rows": [{"x": 1, "y": 3}],
                "columns": [{"name": "x", "type_family": None}, {"name": "y", "type_family": None}],
                "total_rows": 1,
                "truncated": False,
            },
        },
        "bubble_chart": {
            "label_key": "x",
            "size_key": "size",
            "series": [{"key": "y", "label": "Value"}],
            "dataset": {
                "rows": [{"x": 1, "y": 3, "size": 4}],
                "columns": [
                    {"name": "x", "type_family": None},
                    {"name": "y", "type_family": None},
                    {"name": "size", "type_family": None},
                ],
                "total_rows": 1,
                "truncated": False,
            },
        },
        "heatmap_chart": {
            "label_key": "period",
            "series": [{"key": "a", "label": "A"}],
            "dataset": {
                "rows": [{"period": "Jan", "a": 3}],
                "columns": [{"name": "period", "type_family": None}, {"name": "a", "type_family": None}],
                "total_rows": 1,
                "truncated": False,
            },
        },
        "waterfall_chart": {
            "label_key": "step",
            "value_key": "change",
            "baseline": 10,
            "baseline_label": "Start",
            "total_label": "End",
            "dataset": {
                "rows": [{"step": "A", "change": 3}],
                "columns": [{"name": "step", "type_family": None}, {"name": "change", "type_family": None}],
                "total_rows": 1,
                "truncated": False,
            },
        },
        "beeswarm_chart": {
            "label_key": "category",
            "value_key": "value",
            "dataset": {
                "rows": [{"category": "A", "value": 3}],
                "columns": [{"name": "category", "type_family": None}, {"name": "value", "type_family": None}],
                "total_rows": 1,
                "truncated": False,
            },
        },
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
