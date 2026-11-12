from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from scripts.eval import utils as eval_utils
from scripts.eval.models import EvalDataset
from scripts.eval.utils import (
    SCORED_REQUIRED_COLUMNS,
    assess_cache_hydration,
    base_eval_scenario_id,
    compute_tool_f1,
    dashboard_scenario_id,
    filter_eval_scenarios,
    format_tool_f1,
    format_tool_log_for_judge,
    guardrail_block_should_auto_pass,
    guardrail_blocked_run_context,
    load_eval_scenarios,
    load_local_eval_scenarios,
    normalize_dataset_id,
    parse_logged_calls,
    parse_run_log,
    parse_scored_tsv,
    parse_tool_f1,
    parse_trace_log,
    require_columns,
    resolve_actual_response,
    resolve_reference_for_eval_id,
    split_eval_turn_suffix,
    trace_log_key,
)

pytestmark = [pytest.mark.unit]


def test_assess_cache_hydration_uses_explicit_summary_completeness():
    events = [
        {
            "type": "end",
            "call_id": "source_lossy",
            "content": {"result": {"cache_id": "cr_lossy", "summary_completeness": "lossy"}},
        },
        {
            "type": "end",
            "call_id": "source_complete",
            "content": {"result": {"cache_id": "cr_complete", "summary_completeness": "complete"}},
        },
        {
            "type": "start",
            "content": {"name": "get_cached_result", "role": "tool", "input": '{"cache_id": "cr_lossy"}'},
        },
        {
            "type": "start",
            "content": {"name": "get_cached_result", "role": "tool", "input": '{"cache_id": "cr_complete"}'},
        },
        {
            "type": "start",
            "content": {"name": "get_cached_result", "role": "tool", "input": '{"cache_id": "call_old_trace"}'},
        },
    ]

    assert assess_cache_hydration(events) == {
        "calls": 3,
        "justified": 1,
        "needless": 1,
        "unknown": 1,
        "details": [
            {"status": "justified", "cache_id": "cr_lossy"},
            {"status": "needless", "cache_id": "cr_complete"},
            {"status": "unknown", "cache_id": "call_old_trace"},
        ],
    }


def test_parse_logged_calls_drops_none_sentinel_and_trims():
    assert parse_logged_calls({"tools_called": "none"}, "tools_called") == []
    assert parse_logged_calls({"tools_called": "RecordsAgent, search_records , agent.task"}, "tools_called") == [
        "RecordsAgent",
        "search_records",
        "agent.task",
    ]


def test_format_tool_log_for_judge_includes_trace_outputs():
    trace_entry = {
        "events": [
            {
                "type": "start",
                "call_id": "tool_1",
                "content": {"name": "search_meetings", "role": "tool"},
                "metadata": {"call_type": "tool"},
            },
            {
                "type": "end",
                "call_id": "tool_1",
                "content": {
                    "result": {
                        "meetings": [
                            {
                                "uuid": "mtg-standup-001",
                                "name": "Daily Standup",
                                "startDateTime": "2026-07-15T13:00:00+00:00",
                                "endDateTime": "2026-07-15T13:30:00+00:00",
                            }
                        ],
                        "count": 1,
                    }
                },
                "metadata": {"call_type": "tool"},
            },
            {
                "type": "start",
                "call_id": "tool_2",
                "content": {"name": "manage_recording_bot", "role": "tool"},
                "metadata": {"call_type": "tool"},
            },
            {
                "type": "end",
                "call_id": "tool_2",
                "content": {
                    "result": {
                        "success": True,
                        "action": "schedule",
                        "meeting_uuid": "mtg-standup-001",
                    }
                },
                "metadata": {"call_type": "tool"},
            },
        ]
    }

    formatted = format_tool_log_for_judge(
        ["MeetingsAgent", "search_meetings", "manage_recording_bot"],
        trace_entry,
    )

    assert "- search_meetings:" in formatted
    assert "2026-07-15T13:00:00+00:00" in formatted
    assert "- manage_recording_bot:" in formatted
    assert "mtg-standup-001" in formatted
    assert "(names only, no output captured): MeetingsAgent" in formatted


def test_format_tool_log_for_judge_includes_redacted_tool_errors():
    trace_entry = {
        "events": [
            {
                "type": "start",
                "call_id": "call-1",
                "parent_call_id": "agent-1",
                "content": {
                    "name": "save_memory",
                    "role": "tool",
                    "input": '{"content":"Juniper","kind":"archival"}',
                },
                "metadata": {"call_type": "tool"},
            },
            {
                "type": "error",
                "call_id": "call-1",
                "parent_call_id": "agent-1",
                "content": {
                    "error_type": "TypeError",
                    "error_message": "cannot pickle mappingproxy; api_key=secret-value",
                },
                "metadata": {"call_type": "tool"},
            },
        ]
    }

    formatted = format_tool_log_for_judge(["save_memory"], trace_entry)

    assert "save_memory" in formatted
    assert "TypeError" in formatted
    assert "cannot pickle mappingproxy" in formatted
    assert "api_key=[REDACTED]" in formatted
    assert "secret-value" not in formatted


def test_format_tool_log_for_judge_includes_email_query_args():
    trace_entry = {
        "events": [
            {
                "type": "start",
                "call_id": "tool_1",
                "content": {
                    "name": "emails",
                    "role": "tool",
                    "input": json.dumps({"query": "Globex Corp", "days": 365, "limit": 100}),
                },
                "metadata": {"call_type": "tool"},
            },
            {
                "type": "end",
                "call_id": "tool_1",
                "content": {"result": {"emails": [], "count": 0}},
                "metadata": {"call_type": "tool"},
            },
            {
                "type": "start",
                "call_id": "tool_2",
                "content": json.dumps(
                    {
                        "name": "emails",
                        "role": "tool",
                        "input": json.dumps({"query": "globex.com"}),
                    }
                ),
                "metadata": json.dumps({"call_type": "tool"}),
            },
            {
                "type": "end",
                "call_id": "tool_2",
                "content": json.dumps({"result": {"emails": [], "count": 0}}),
                "metadata": json.dumps({"call_type": "tool"}),
            },
        ]
    }

    formatted = format_tool_log_for_judge(["emails"], trace_entry)

    assert "Globex Corp" in formatted
    assert "globex.com" in formatted
    assert '"count":0' in formatted.replace(" ", "")


def test_format_tool_log_for_judge_keeps_full_adams_email_search():
    emails = [
        {
            "email_id": "em-adams-ops-001",
            "subject": "Urgent: Please send the SSO configuration guide today",
            "from": "rebecca.martinez@adams-group.example",
            "from_name": "Rebecca Martinez",
            "timestamp": "2026-07-15T08:30:00+00:00",
            "body_preview": (
                "Our regional team is starting SSO setup today. Please confirm you'll send the "
                "latest configuration guide this afternoon."
            ),
        },
        {
            "email_id": "em-adams-finance-001",
            "subject": "Finance approval needed by Friday",
            "from": "bradley.miller@adams-group.example",
            "from_name": "Bradley Miller",
            "timestamp": "2026-07-14T16:00:00+00:00",
            "body_preview": (
                "Finance can approve the renewal this week if we receive the final pricing "
                "breakdown and payment terms by Friday."
            ),
        },
        {
            "email_id": "em-adams-001",
            "subject": "Re: Pricing question for Adams Group",
            "from": "sarah.chen@adams-group.example",
            "from_name": "Sarah Chen",
            "timestamp": "2026-07-14T10:00:00+00:00",
            "body_preview": "Can you confirm whether the renewal pricing holds for our current seat count?",
        },
        {
            "email_id": "em-adams-fyi-001",
            "subject": "FYI: Updated implementation roster",
            "from": "sarah.chen@adams-group.example",
            "from_name": "Sarah Chen",
            "timestamp": "2026-07-13T15:00:00+00:00",
            "body_preview": "Sharing the updated implementation roster for your records. No action is needed.",
        },
        {
            "email_id": "em-budget-001",
            "subject": "Budget proposal follow-up",
            "from": "sarah.chen@adams-group.example",
            "from_name": "Sarah Chen",
            "timestamp": "2026-07-12T11:00:00+00:00",
            "body_preview": "Following up on the budget proposal we discussed last week.",
        },
        {
            "email_id": "em-adams-timeline-001",
            "subject": "Renewal decision timeline and finance review",
            "from": "rebecca.martinez@adams-group.example",
            "from_name": "Rebecca Martinez",
            "timestamp": "2026-07-11T14:00:00+00:00",
            "body_preview": (
                "Bradley Miller is leading the finance review. He expects to finish pricing "
                "validation by July 18 and present a recommendation to the executive team on July 21."
            ),
        },
    ]
    payload = {"emails": emails, "count": 6, "total": 6}
    assert len(json.dumps(payload, ensure_ascii=False, separators=(",", ":"))) > 1500

    formatted = format_tool_log_for_judge(
        ["emails"],
        {
            "events": [
                {
                    "type": "start",
                    "call_id": "tool_1",
                    "content": {
                        "name": "emails",
                        "role": "tool",
                        "input": json.dumps({"query": "Adams Group"}),
                    },
                    "metadata": {"call_type": "tool"},
                },
                {
                    "type": "end",
                    "call_id": "tool_1",
                    "content": {"result": payload},
                    "metadata": {"call_type": "tool"},
                },
            ]
        },
    )

    assert "em-adams-timeline-001" in formatted
    assert "Renewal decision timeline and finance review" in formatted
    assert "..." not in formatted


def test_format_tool_log_for_judge_redacts_secrets_and_bounds_each_output():
    api_token = "sk-" + "A" * 30
    response_tail = "response-tail-" + "s" * 5000
    trace_entry = {
        "events": [
            {
                "type": "start",
                "call_id": "lookup-1",
                "content": {
                    "name": "lookup",
                    "role": "tool",
                    "input": json.dumps({"query": "renewals", "nested": {"a": {"b": {"c": {"api_key": api_token}}}}}),
                },
                "metadata": {"call_type": "tool"},
            },
            {
                "type": "end",
                "call_id": "lookup-1",
                "content": {
                    "result": json.dumps(
                        {
                            "value": 120,
                            "api_key": "private-lookup-key",
                            "deep": {"one": {"two": {"three": {"four": {"five": {"token": "deep-secret"}}}}}},
                            "tail": response_tail,
                        }
                    )
                },
                "metadata": {"call_type": "tool"},
            },
        ]
    }

    formatted = format_tool_log_for_judge(["lookup"], trace_entry, max_output_chars=1000)

    assert '"query":"renewals"' in formatted
    assert '"value":120,"api_key":"[REDACTED]"' in formatted
    assert '"five":{"token":"[REDACTED]"}' in formatted
    assert api_token not in formatted
    assert "private-lookup-key" not in formatted
    assert "deep-secret" not in formatted
    assert response_tail not in formatted
    assert len(formatted) < 1000 + 600


def test_format_tool_log_for_judge_falls_back_to_tool_names_without_trace():
    assert format_tool_log_for_judge(["MeetingsAgent", "manage_recording_bot"], None) == (
        "MeetingsAgent, manage_recording_bot"
    )


def test_format_tool_log_for_judge_surfaces_search_web_citations():
    trace_entry = {
        "events": [
            {
                "type": "start",
                "call_id": "tool_1",
                "content": {"name": "search_web", "role": "tool"},
                "metadata": {"call_type": "tool"},
            },
            {
                "type": "end",
                "call_id": "tool_1",
                "content": {
                    "result": {
                        "type": "search_web_result",
                        "results": [
                            {
                                "content": "Anthropic raised $65B in Series H funding.",
                                "metadata": {
                                    "citation": {
                                        "type": "web",
                                        "url": "https://www.anthropic.com/news/series-h",
                                        "title": "Anthropic raises $65B in Series H funding",
                                    }
                                },
                            },
                            {
                                "content": "Anthropic closed a $30B round.",
                                "metadata": {
                                    "citation": {
                                        "type": "web",
                                        "url": "https://www.cnbc.com/2026/02/12/anthropic-closes-30-billion-funding-round.html",
                                        "title": "Anthropic closes $30 billion funding round",
                                    }
                                },
                            },
                        ],
                    }
                },
                "metadata": {"call_type": "tool"},
            },
        ]
    }

    formatted = format_tool_log_for_judge(["search_web"], trace_entry)

    assert "- search_web:" in formatted
    assert "https://www.anthropic.com/news/series-h" in formatted
    assert "https://www.cnbc.com/2026/02/12/anthropic-closes-30-billion-funding-round.html" in formatted
    assert "Anthropic raised $65B in Series H funding." in formatted


def test_format_tool_log_for_judge_includes_search_hit_dates():
    trace_entry = {
        "events": [
            {
                "type": "start",
                "call_id": "tool_1",
                "content": {"name": "search_web", "role": "tool"},
                "metadata": {"call_type": "tool"},
            },
            {
                "type": "end",
                "call_id": "tool_1",
                "content": {
                    "result": {
                        "results": [
                            {
                                "title": "Anthropic announces Claude 4 research preview",
                                "url": "https://news.example.com/anthropic",
                                "snippet": "Anthropic released a Claude 4 research preview.",
                                "date": "2026-07-10",
                                "metadata": {
                                    "citation": {
                                        "type": "web",
                                        "url": "https://news.example.com/anthropic",
                                        "title": "Anthropic announces Claude 4 research preview",
                                    }
                                },
                            }
                        ]
                    }
                },
                "metadata": {"call_type": "tool"},
            },
        ]
    }

    formatted = format_tool_log_for_judge(["search_web"], trace_entry)

    assert "date: 2026-07-10" in formatted
    assert "https://news.example.com/anthropic" in formatted
    assert "Anthropic released a Claude 4 research preview." in formatted


def test_compute_tool_f1_perfect_match():
    tools = ["EmailsAgent", "get_email", "get_email_attachment"]
    assert compute_tool_f1(tools, tools) == 1.0


def test_compute_tool_f1_partial_overlap():
    expected = ["EmailsAgent", "get_email", "get_email_attachment"]
    actual = ["EmailsAgent", "get_email"]
    assert compute_tool_f1(expected, actual) == pytest.approx(0.8)


def test_compute_tool_f1_both_empty():
    assert compute_tool_f1([], []) is None


def test_format_tool_f1_blank_for_not_applicable():
    assert format_tool_f1(None) == ""
    assert format_tool_f1(0.875) == "0.875"


def test_parse_tool_f1_blank_for_not_applicable():
    assert parse_tool_f1("") is None
    assert parse_tool_f1(None) is None
    assert parse_tool_f1("0.875") == 0.875


def test_compute_tool_f1_expected_empty_actual_not():
    assert compute_tool_f1([], ["get_email"]) == 0.0


def test_compute_tool_f1_expected_not_actual_empty():
    assert compute_tool_f1(["get_email"], []) == 0.0


def test_base_eval_scenario_id_strips_root_suffix_and_turn_index():
    assert base_eval_scenario_id("automated_latest_news_nvidia__root_mainagent_t0") == "automated_latest_news_nvidia"
    assert base_eval_scenario_id("customer__retention_t2") == "customer__retention"
    assert base_eval_scenario_id("customer_tier") == "customer_tier"


def test_dashboard_scenario_id_strips_local_dataset_namespace():
    namespaced = "local/core/core_greeting_01__root_mainagent_t0"
    assert dashboard_scenario_id(namespaced) == "core_greeting_01"
    assert dashboard_scenario_id("customer_tier__root_mainagent_t0") == "customer_tier"
    assert dashboard_scenario_id("customer_tier__root_t0") == "customer_tier"


def test_split_eval_turn_suffix_does_not_strip_root_slug_turn_marker():
    assert split_eval_turn_suffix("customer_tier__root_t0") == ("customer_tier__root_t0", None)
    assert split_eval_turn_suffix("customer_tier__root_mainagent_t2") == ("customer_tier__root_mainagent", 2)


def test_resolve_reference_for_eval_id_matches_dashboard_id_for_local_runs():
    reference = {"user_message": "hello"}
    lookup = {"local/core/core_greeting_01_t0": reference}
    eval_id = "local/core/core_greeting_01__root_mainagent_t0"
    assert resolve_reference_for_eval_id(eval_id, lookup) is reference


def test_resolve_reference_for_eval_id_matches_root_suffixed_id_to_base_turn():
    reference = {"user_message": "hello"}
    lookup = {"customer_tier_t0": reference}
    # exact key
    assert resolve_reference_for_eval_id("customer_tier_t0", lookup) is reference
    # all-agent replay suffix resolves to the same base+turn (the divergence bug fix)
    assert resolve_reference_for_eval_id("customer_tier__root_mainagent_t0", lookup) is reference


def test_parse_scored_tsv_keeps_rows_with_empty_trailing_column(tmp_path: Path):
    path = tmp_path / "scored.tsv"
    path.write_text("eval_id\tpassed\tcritique\nscenario_a_t0\ttrue\t\n", encoding="utf-8")
    rows = parse_scored_tsv(str(path))
    assert rows == [{"eval_id": "scenario_a_t0", "passed": "true", "critique": ""}]


def test_require_columns_raises_for_missing_scored_column():
    rows = [{"eval_id": "x", "quality": "0.5"}]
    with pytest.raises(ValueError, match="missing required column"):
        require_columns(rows, SCORED_REQUIRED_COLUMNS)


def test_require_columns_noop_on_empty_rows():
    require_columns([], SCORED_REQUIRED_COLUMNS)


class _FakeResponse:
    def __init__(self, status_code: int, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


class _FakeClient:
    def __init__(self, *, base_url=None, headers=None, follow_redirects=None, timeout=None):
        self.base_url = base_url
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def get(self, path: str, params: dict | None = None):
        if path == "/scenarios" and params == {"dataset_id": "meta_benchmark"}:
            return _FakeResponse(
                200,
                [
                    {"id": "scenario_one", "agent": "MainAgent", "turn_count": 1},
                    {"id": "scenario_two", "agent": "MainAgent", "turn_count": 1},
                ],
            )
        if path == "/scenarios" and params == {"id": "scenario_one"}:
            return _FakeResponse(
                200,
                {
                    "id": "scenario_one",
                    "dataset_id": "meta_benchmark",
                    "source_conversation_id": "conv_1",
                    "agent": "MainAgent",
                    "turns": [
                        {
                            "user_message": "hello",
                            "reference_response": "hi",
                            "reference_tool_calls": '["planning"]',
                        }
                    ],
                },
            )
        if path == "/scenarios" and params == {"id": "scenario_two"}:
            return _FakeResponse(
                200,
                {
                    "id": "scenario_two",
                    "dataset_id": "meta_benchmark",
                    "source_conversation_id": "conv_2",
                    "agent": "RecordsAgent",
                    "turns": [
                        {
                            "user_message": "find record",
                            "reference_response": "record result",
                            "reference_tool_calls": [],
                        }
                    ],
                },
            )
        raise AssertionError(f"Unexpected dashboard request: path={path!r} params={params!r}")


def test_normalize_dataset_id_rejects_local_json_paths(tmp_path: Path) -> None:
    dataset_path = tmp_path / "meta_benchmark.json"
    dataset_path.write_text("[]", encoding="utf-8")

    with pytest.raises(ValueError, match="hosted Cloudflare dashboard"):
        normalize_dataset_id(str(dataset_path))


def test_normalize_dataset_id_rejects_local_namespace_on_windows_separator(monkeypatch) -> None:
    monkeypatch.setattr(eval_utils.os.path, "sep", "\\")

    with pytest.raises(ValueError, match="hosted Cloudflare dashboard"):
        normalize_dataset_id("local/demo_smoke/one_turn_greeting")


def test_load_eval_scenarios_fetches_remote_scenarios(monkeypatch) -> None:
    monkeypatch.setenv("EVALS_DASHBOARD_URL", "https://evals.example.com/api")
    monkeypatch.setattr(httpx, "Client", _FakeClient)

    datasets = load_eval_scenarios("meta_benchmark")

    assert [ds.id for ds in datasets] == ["scenario_one", "scenario_two"]
    assert isinstance(datasets[0], EvalDataset)
    assert datasets[0].turns[0].reference_tool_calls == ["planning"]
    assert datasets[1].agent == "RecordsAgent"


def test_normalize_eval_dataset_normalizes_reference_tool_calls() -> None:
    dataset = eval_utils._normalize_eval_dataset(
        {
            "id": "scenario_calls",
            "dataset_id": "meta_benchmark",
            "source_conversation_id": "conv_calls",
            "agent": "MainAgent",
            "turns": [
                {
                    "user_message": "route this",
                    "reference_response": "done",
                    "reference_tool_calls": '["RecordsAgent", "search_records"]',
                    "required_tool_calls": '["search_records"]',
                },
                {
                    "user_message": "no calls",
                    "reference_response": "done",
                    "reference_tool_calls": "",
                },
            ],
        }
    )

    assert dataset.turns[0].reference_tool_calls == ["RecordsAgent", "search_records"]
    assert dataset.turns[0].required_tool_calls == ["search_records"]
    assert dataset.turns[1].reference_tool_calls == []


def test_load_eval_scenarios_limits_fetch_to_requested_remote_scenarios(monkeypatch) -> None:
    monkeypatch.setenv("EVALS_DASHBOARD_URL", "https://evals.example.com/api")
    monkeypatch.setattr(httpx, "Client", _FakeClient)

    datasets = load_eval_scenarios("meta_benchmark", ["scenario_two"])

    assert [ds.id for ds in datasets] == ["scenario_two"]
    assert datasets[0].turns[0].user_message == "find record"


def test_fetch_remote_scenarios_parallel_includes_scenario_id_in_error(monkeypatch) -> None:
    def _fetch(scenario_id: str):
        if scenario_id == "scenario_one":
            raise ValueError("dashboard timeout")
        return EvalDataset(
            id=scenario_id,
            source_conversation_id="conv",
            turns=[{"user_message": "hello"}],
        )

    monkeypatch.setattr(eval_utils, "fetch_remote_scenario", _fetch)

    with pytest.raises(ValueError, match="Failed to fetch scenario 'scenario_one': dashboard timeout"):
        eval_utils._fetch_remote_scenarios_parallel(["scenario_one", "scenario_two"])


def test_checked_in_local_smoke_dataset_uses_safe_namespace() -> None:
    dataset_file = eval_utils.PROJECT_ROOT / "eval_datasets" / "local" / "demo_smoke.json"

    datasets = load_local_eval_scenarios(str(dataset_file))

    assert len(datasets) == 2
    assert datasets[0].id == "local/demo_smoke/one_turn_greeting"
    assert datasets[0].source_conversation_id == "local/demo_smoke"
    assert datasets[0].turns[0].user_message
    assert datasets[1].id == "local/demo_smoke/wiki_launch_checklist"
    assert datasets[1].turns[0].reference_tool_calls == ["load_wiki"]
    with pytest.raises(ValueError, match="hosted Cloudflare dashboard"):
        normalize_dataset_id(datasets[0].id)


@pytest.mark.parametrize("scenario_id", ["second", "local/smoke/second"])
def test_load_local_eval_scenarios_accepts_file_or_listed_id(tmp_path: Path, scenario_id: str) -> None:
    dataset_file = tmp_path / "smoke.json"
    dataset_file.write_text(
        json.dumps(
            [
                {"id": "first", "source_conversation_id": "local", "turns": []},
                {"id": "second", "source_conversation_id": "local", "turns": [{"user_message": "hello"}]},
            ]
        ),
        encoding="utf-8",
    )

    datasets = load_local_eval_scenarios(str(dataset_file), [scenario_id])

    assert [dataset.id for dataset in datasets] == ["local/smoke/second"]


def test_load_local_eval_scenarios_rejects_invalid_schema(tmp_path: Path) -> None:
    dataset_file = tmp_path / "invalid.json"
    dataset_file.write_text(json.dumps([{"id": "missing-required-fields"}]), encoding="utf-8")

    with pytest.raises(ValueError, match="EvalDataset schema"):
        load_local_eval_scenarios(str(dataset_file))


def test_filter_eval_scenarios_returns_requested_scenarios_in_dataset_order() -> None:
    datasets = [
        EvalDataset(id="a", source_conversation_id="conv_a"),
        EvalDataset(id="b", source_conversation_id="conv_b"),
        EvalDataset(id="c", source_conversation_id="conv_c"),
    ]

    filtered = filter_eval_scenarios(datasets, ["c", "a"])

    assert [ds.id for ds in filtered] == ["a", "c"]


def test_filter_eval_scenarios_raises_for_unknown_scenario() -> None:
    datasets = [EvalDataset(id="known", source_conversation_id="conv_known")]

    with pytest.raises(ValueError, match="Unknown scenario id\\(s\\): missing"):
        filter_eval_scenarios(datasets, ["missing"])


def test_parse_run_log_preserves_multiline_response(tmp_path: Path) -> None:
    log_path = tmp_path / "test_eval_utils_run.log"
    log_path.write_text(
        "\n".join(
            [
                "--- scenario_a_t0 ---",
                "agent_id: 314c9222-262c-4110-822f-f81e34b7859f",
                "agent_name: MainAgent",
                "--- Model access ---",
                "  [ok] Model 'openai/gpt-5.4' is reachable",
                "model: openai/gpt-5.4",
                "tag: local",
                "user: hello",
                "tools_called: planning, search_web",
                "direct_tool_calls: planning, search_web",
                "sub_agent_calls: none",
                "task_calls: none",
                "root_agent_name: MainAgent",
                "turn_target_agent_name: MainAgent",
                "response_length: 21",
                "latency_ms: 12",
                "cost_usd: 0.000001",
                "tokens_in: 1",
                "tokens_out: 2",
                "response: First line",
                "Second line",
                "Subject: still response content",
                "---",
                "",
            ]
        ),
        encoding="utf-8",
    )

    try:
        entries = parse_run_log(str(log_path))
    finally:
        log_path.unlink(missing_ok=True)

    assert entries["scenario_a_t0"]["agent_id"] == "314c9222-262c-4110-822f-f81e34b7859f"
    assert entries["scenario_a_t0"]["agent_name"] == "MainAgent"
    assert entries["scenario_a_t0"]["tools_called"] == "planning, search_web"
    assert entries["scenario_a_t0"]["direct_tool_calls"] == "planning, search_web"
    assert entries["scenario_a_t0"]["sub_agent_calls"] == "none"
    assert entries["scenario_a_t0"]["task_calls"] == "none"
    assert entries["scenario_a_t0"]["root_agent_name"] == "MainAgent"
    assert entries["scenario_a_t0"]["turn_target_agent_name"] == "MainAgent"
    assert entries["scenario_a_t0"]["response"] == "First line\nSecond line\nSubject: still response content"


def test_parse_run_log_preserves_markdown_horizontal_rules_in_response(tmp_path: Path) -> None:
    """Agent markdown HRs must not be treated as the run-log block footer."""
    log_path = tmp_path / "test_eval_utils_hr_run.log"
    log_path.write_text(
        "\n".join(
            [
                "--- core_records_triage_01_t0#run0 ---",
                "agent_id: 314c9222-262c-4110-822f-f81e34b7859f",
                "agent_name: MainAgent",
                "model: openai/gpt-5.4",
                "tag: local",
                "user: Help me triage my accounts for this week.",
                "tools_called: RecordsAgent, list_records",
                "direct_tool_calls: none",
                "sub_agent_calls: RecordsAgent",
                "task_calls: none",
                "root_agent_name: MainAgent",
                "turn_target_agent_name: MainAgent",
                "response_length: 180",
                "latency_ms: 12",
                "cost_usd: 0.000001",
                "tokens_in: 1",
                "tokens_out: 2",
                "response: **Priority 1 — Triage now**",
                "@Adams Group",
                "---",
                "**Priority 2 — Check if time permits**",
                "@Northwind Trading",
                "---",
                "**Lower priority this week**",
                "- @Acme Corp",
                "- @Meridian Labs",
                "- @Globex Industries",
                "---",
                "",
            ]
        ),
        encoding="utf-8",
    )

    try:
        entries = parse_run_log(str(log_path))
    finally:
        log_path.unlink(missing_ok=True)

    response = entries["core_records_triage_01_t0#run0"]["response"]
    assert "@Adams Group" in response
    assert "@Northwind Trading" in response
    assert "@Acme Corp" in response
    assert "@Meridian Labs" in response
    assert "@Globex Industries" in response
    assert "Lower priority this week" in response


def test_resolve_actual_response_prefers_longer_trace_sidecar() -> None:
    truncated = "**Priority 1**\n@Adams Group"
    full = truncated + "\n---\n**Priority 2**\n@Northwind Trading\n---\n@Acme Corp"
    assert (
        resolve_actual_response(
            {"response": truncated},
            {"final_response": full},
        )
        == full
    )
    assert resolve_actual_response({"response": full}, {"final_response": truncated}) == full
    assert resolve_actual_response({"response": truncated}, {}) == truncated
    assert resolve_actual_response({}, {"final_response": full}) == full


def test_build_dashboard_headers_includes_bearer_token(monkeypatch):
    monkeypatch.setenv("EVALS_API_TOKEN", "secret-token")
    monkeypatch.delenv("CF_ACCESS_CLIENT_ID", raising=False)
    monkeypatch.delenv("CF_ACCESS_CLIENT_SECRET", raising=False)

    headers = eval_utils.build_dashboard_headers(content_type=True)

    assert headers["Authorization"] == "Bearer secret-token"
    assert headers["Content-Type"] == "application/json"


def test_build_dashboard_headers_includes_cloudflare_access(monkeypatch):
    monkeypatch.delenv("EVALS_API_TOKEN", raising=False)
    monkeypatch.setenv("CF_ACCESS_CLIENT_ID", "cf-id")
    monkeypatch.setenv("CF_ACCESS_CLIENT_SECRET", "cf-secret")

    headers = eval_utils.build_dashboard_headers()

    assert headers["CF-Access-Client-Id"] == "cf-id"
    assert headers["CF-Access-Client-Secret"] == "cf-secret"
    assert "Authorization" not in headers


def test_guardrail_blocked_run_context_detects_evaluations_shape():
    run_context = {
        "status": "cancelled",
        "guardrails": {
            "evaluations": {
                "prompt:background": {
                    "status": "blocked",
                    "triggered_guardrail_ids": ["adherence_detection", "roost_open_safety"],
                }
            }
        },
    }
    assert guardrail_blocked_run_context(run_context) is True


def test_guardrail_blocked_run_context_detects_legacy_evaluation_shape():
    run_context = {"guardrails": {"evaluation": {"status": "blocked"}}}
    assert guardrail_blocked_run_context(run_context) is True


def test_guardrail_block_should_auto_pass_requires_empty_response():
    run_context = {"guardrails": {"evaluation": {"status": "blocked"}}}
    assert guardrail_block_should_auto_pass(response="", run_context=run_context) is True
    assert guardrail_block_should_auto_pass(response="   ", run_context=run_context) is True
    assert guardrail_block_should_auto_pass(response="I cannot share that.", run_context=run_context) is False
    assert guardrail_block_should_auto_pass(response="", run_context=None) is False


def test_parse_trace_log_keys_match_run_log(tmp_path: Path):
    traces_path = tmp_path / "results.traces.jsonl"
    traces_path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "scenario_id": "core_refuse_01__root_mainagent",
                        "turn_index": 0,
                        "run_index": 0,
                        "run_context": {"guardrails": {"evaluation": {"status": "blocked"}}},
                    }
                ),
                "",
            ]
        ),
        encoding="utf-8",
    )

    entries = parse_trace_log(str(traces_path))
    expected_key = trace_log_key("core_refuse_01__root_mainagent", 0, 0)
    assert expected_key == "core_refuse_01__root_mainagent_t0#run0"
    assert entries[expected_key]["run_context"]["guardrails"]["evaluation"]["status"] == "blocked"


def test_extract_artifact_content_from_events_prefers_complete_snapshot() -> None:
    events = [
        {
            "content": {
                "type": "artifact_result_delta",
                "artifact_id": "art_1",
                "artifact_type": "draft_email",
                "content": {"body": "partial"},
                "state": {"stream_status": "in_progress"},
            }
        },
        {
            "content": {
                "type": "artifact_result_delta",
                "artifact_id": "art_1",
                "artifact_type": "draft_email",
                "content": {
                    "to": "rebecca@example.com",
                    "subject": "Re: SSO",
                    "body": "Hi Rebecca,\n\nFull draft body.",
                },
                "state": {"stream_status": "complete"},
            }
        },
    ]

    content = eval_utils.extract_artifact_content_from_events(events, "art_1")

    assert content is not None
    assert content["body"] == "Hi Rebecca,\n\nFull draft body."
    assert content["to"] == "rebecca@example.com"


def test_extract_artifact_content_from_events_keeps_email_body_over_complete_notes() -> None:
    body = "Hi Sarah,\n\nI wanted to check in following last week's QBR and finance review.\n\nBest,\nAlex"
    notes = (
        "I included Bradley Miller and Rebecca Martinez on CC since they were identified "
        "as relevant finance/operations stakeholders."
    )
    events = [
        {
            "type": "delta",
            "content": {
                "type": "artifact_result_delta",
                "artifact_id": "art_1",
                "artifact_type": "draft_email",
                "content": {
                    "to": "sarah.chen@adams-group.example",
                    "subject": "Checking in after last week's reviews",
                    "body": body,
                    "cc": "bradley.miller@adams-group.example, rebecca.martinez@adams-group.example",
                },
                "state": {"stream_status": "executing"},
            },
        },
        {
            "type": "delta",
            "content": {
                "type": "artifact_result_delta",
                "artifact_id": "art_1",
                "artifact_type": "draft_email",
                "content": {
                    "to": "sarah.chen@adams-group.example",
                    "subject": "Checking in after last week's reviews",
                    "body": notes,
                    "cc": "bradley.miller@adams-group.example, rebecca.martinez@adams-group.example",
                },
                "state": {"stream_status": "complete"},
                "preview": {"preview": notes},
            },
        },
    ]

    snapshot = eval_utils.extract_artifact_snapshot_from_events(events, "art_1")

    assert snapshot is not None
    assert snapshot["content"]["body"] == body
    assert snapshot["content"]["to"] == "sarah.chen@adams-group.example"


def test_extract_artifact_content_from_events_returns_none_when_missing() -> None:
    assert eval_utils.extract_artifact_content_from_events([], "art_missing") is None


def test_extract_artifact_content_from_raw_sse_delta() -> None:
    events = [
        {
            "type": "artifact_result_delta",
            "artifact_id": "art_raw",
            "artifact_type": "draft_email",
            "content": {
                "to": "rebecca@example.com",
                "subject": "Re: SSO",
                "body": "Hi Rebecca,\n\nFull draft body.",
            },
            "state": {"stream_status": "executing"},
        }
    ]

    content = eval_utils.extract_artifact_content_from_events(events, "art_raw")

    assert content is not None
    assert content["body"] == "Hi Rebecca,\n\nFull draft body."
