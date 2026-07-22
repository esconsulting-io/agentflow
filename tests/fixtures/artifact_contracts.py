"""Shared artifact contract fixtures used by preview and endpoint tests."""

from __future__ import annotations

MINIMAL_CONTENT_BY_TYPE: dict[str, dict] = {
    "draft_email": {"to": "a@b.com", "subject": "Hi", "body": "body"},
    "draft_meeting_invite": {
        "name": "Kickoff",
        "startDateTime": "2026-01-01T00:00:00Z",
        "endDateTime": "2026-01-01T01:00:00Z",
    },
    "draft_slack_message": {"channel": "#general", "text": "hello"},
    "draft_linear_issue": {"version": 1, "title": "Investigate churn risk"},
    "draft_skill": {
        "name": "customer-communications",
        "description": "Draft clear customer communications.",
        "body": "Use this skill when drafting customer communications.",
        "tags": [],
        "files": [],
    },
    "draft_artifact_renderer": {
        "render_spec": {
            "version": 1,
            "sections": [
                {
                    "key": "overview",
                    "title": "Overview",
                    "fields": [
                        {
                            "key": "health",
                            "label": "Health",
                            "kind": "status",
                            "options": [
                                {"value": "healthy", "label": "Healthy", "tone": "positive"},
                                {"value": "at_risk", "label": "At risk", "tone": "warning"},
                            ],
                        },
                        {"key": "summary", "label": "Summary", "kind": "text"},
                    ],
                }
            ],
        },
        "example_content": {
            "health": "healthy",
            "summary": "Account is healthy.",
        },
    },
    "draft_task": {"name": "Follow up"},
    "crm_change": {
        "operation": "update",
        "object_type": "accounts",
        "record_id": "acct-123",
        "record_name": "Acme",
        "changes": [
            {
                "field": "status",
                "field_id": "field-status",
                "label": "Status",
                "field_type": "text",
                "old_value": "Inactive",
                "new_value": "Active",
            }
        ],
    },
    "crm_batch_change": {
        "operation": "update",
        "object_type": "accounts",
        "records": [
            {
                "record_id": "acct-123",
                "record_name": "Acme",
                "changes": [
                    {
                        "field": "status",
                        "field_id": "field-status",
                        "label": "Status",
                        "field_type": "text",
                        "old_value": "Inactive",
                        "new_value": "Active",
                    }
                ],
            },
            {
                "record_id": "acct-456",
                "record_name": "Beta",
                "changes": [
                    {
                        "field": "status",
                        "field_id": "field-status",
                        "label": "Status",
                        "field_type": "text",
                        "old_value": "Inactive",
                        "new_value": "Active",
                    }
                ],
            },
        ],
    },
    "draft_custom_field": {
        "object_type": "accounts",
        "label": "Sponsor Status",
        "field_type": "picklist",
        "options": ["Identified", "Engaged"],
    },
    "crm_batch_result": {
        "operation": "update",
        "object_type": "contacts",
        "summary": {"requested": 1, "succeeded": 1, "failed": 0},
        "results": [{"index": 0, "ok": True, "id": "contact-123", "name": "Maria Chen"}],
    },
    "automation": {
        "journeyUuid": "journey-123",
        "name": "Hourly check-in",
        "status": "ACTIVE",
        "metadata": {"automation": {"source": {"type": "conversation", "id": "conv_123"}}},
    },
    "draft_plan": {
        "version": 1,
        "title": "My plan",
        "steps": [{"id": "step_1", "content": "step 1", "status": "pending", "order": 0}],
    },
    "report": {"title": "Report title", "content": "# heading"},
    "account_summary": {"account_name": "Acme", "summary": "..."},
    "account_health": {"risk_level": "low", "health_score": 80},
    "account_recommendations": {"recommendations": [{"title": "rec", "type": "t"}]},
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
    "python_execution_result": {"status": "success", "stdout": "hello\n", "code_executed": "print('hello')"},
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
