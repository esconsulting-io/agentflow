from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from scripts.eval import judge as eval_judge
from scripts.eval.judge_prompts import JUDGE_RUBRIC, JUDGE_SYSTEM_PROMPT

pytestmark = [pytest.mark.unit]


def test_strip_internal_tags_normalizes_self_closing_mention_tags():
    raw = (
        "### 1. Urgent — "
        '<mention type="account" id="acc-adams-001" name="Adams Group" />\n'
        "### 2. High — "
        '<mention type="account" id="acc-northwind-001" name="Northwind Trading" />'
    )
    cleaned = eval_judge._strip_internal_tags(raw)
    assert "@Adams Group" in cleaned
    assert "@Northwind Trading" in cleaned
    assert "<mention" not in cleaned


def test_strip_internal_tags_normalizes_mention_tags_with_inner_text():
    raw = '<mention type="team" id="team-1" name="Ops">@Ops</mention>'
    cleaned = eval_judge._strip_internal_tags(raw)
    assert cleaned == "@Ops"


def test_strip_internal_tags_normalizes_cite_tags():
    raw = 'See <cite type="email" id="em-1" subject="Pricing question" from="sarah@example.com"></cite> for details.'
    cleaned = eval_judge._strip_internal_tags(raw)
    assert cleaned == "See [Pricing question] for details."


def test_strip_internal_tags_normalizes_web_cite_tags_with_url():
    raw = 'Funding news <cite type="web" url="https://example.com/news" title="Anthropic raises $65B"></cite>.'
    cleaned = eval_judge._strip_internal_tags(raw)
    assert cleaned == "Funding news [Anthropic raises $65B — https://example.com/news]."


def test_strip_internal_tags_preserves_plain_text_account_names():
    raw = "Prioritize Adams Group first. Acme Corp renews 2026-09-30."
    assert eval_judge._strip_internal_tags(raw) == raw


def test_normalize_structured_tags_handles_triage_style_response():
    raw = (
        "Here’s your account triage for this week.\n\n"
        '### 1. Urgent — <mention type="account" id="acc-adams-001" name="Adams Group" />\n'
        '### 2. High — <mention type="account" id="acc-northwind-001" name="Northwind Trading" />\n'
        '### 3. Medium — <mention type="account" id="acc-acme-001" name="Acme Corp" />\n'
        '### 4. Monitor — <mention type="account" id="acc-meridian-001" name="Meridian Labs" />\n'
        '### 5. Low — <mention type="account" id="acc-globex-001" name="Globex Industries" />'
    )
    cleaned = eval_judge._strip_internal_tags(raw)
    for account in (
        "Adams Group",
        "Northwind Trading",
        "Acme Corp",
        "Meridian Labs",
        "Globex Industries",
    ):
        assert f"@{account}" in cleaned


def test_actual_response_outline_indexes_later_headings():
    response = (
        "### Emails that need a reply\n"
        "1. Urgent SSO guide request\n\n"
        "### Draft: SSO configuration guide\n"
        "Hi Rebecca, we will send the latest guide this afternoon.\n\n"
        "### Draft: Finance approval\n"
        "Hi David, confirming we can meet Friday.\n\n"
        "### Draft: Renewal pricing\n"
        "Hi Sarah, the 125-seat pricing still holds.\n\n"
        "### Emails that do not need a reply\n"
        "- FYI: Updated implementation roster\n"
        "- Budget proposal follow-up\n"
        "- Renewal decision timeline and finance review\n"
    )

    outline = eval_judge._actual_response_outline(response)

    assert "5 sections:" in outline
    assert "Emails that need a reply" in outline
    assert "Draft: Finance approval" in outline
    assert "Emails that do not need a reply" in outline
    assert f"{len(response.strip())} characters" in outline


def test_actual_response_outline_falls_back_to_bold_sections():
    response = "**Needs reply**\nSSO request\n\n**No reply needed**\nFYI roster"
    outline = eval_judge._actual_response_outline(response)
    assert "2 sections:" in outline
    assert "Needs reply" in outline
    assert "No reply needed" in outline


def test_actual_response_outline_handles_empty_response():
    assert eval_judge._actual_response_outline("") == "(empty response)"
    assert eval_judge._actual_response_outline("(empty response)") == "(empty response)"


def test_actual_response_outline_counts_markdown_section_breaks():
    response = (
        "**Priority 1 — Triage now**\n"
        "@Adams Group\n"
        "---\n"
        "**Priority 2 — Check if time permits**\n"
        "@Northwind Trading\n"
        "---\n"
        "**Lower priority this week**\n"
        "- @Acme Corp"
    )
    outline = eval_judge._actual_response_outline(response)
    assert "2 markdown section-break line(s)" in outline
    assert "Priority 2 — Check if time permits" in outline
    assert "Lower priority this week" in outline


def test_neutralize_markdown_horizontal_rules_keeps_later_sections():
    response = "Adams Group\n---\nNorthwind Trading\n***\nAcme Corp"
    neutralized = eval_judge._neutralize_markdown_horizontal_rules(response)
    assert "---" not in neutralized
    assert "***" not in neutralized
    assert neutralized.count("[markdown section break]") == 2
    assert "Northwind Trading" in neutralized
    assert "Acme Corp" in neutralized


def test_judge_prompt_requires_full_response_read_before_incomplete():
    assert "{actual_response_outline}" in JUDGE_RUBRIC
    assert "do not invent omissions" in JUDGE_RUBRIC.lower()
    assert "short, readable critique" in JUDGE_RUBRIC
    assert "Do **not** open with a field-by-field" in JUDGE_RUBRIC
    assert "Do not inventory or fail on UUIDs" in JUDGE_RUBRIC
    assert "Write a short, readable critique a human can scan" in JUDGE_SYSTEM_PROMPT
    assert 'Never set `primary_failure` to "incomplete" for an item you can quote' in JUDGE_RUBRIC
    assert "Read the entire actual_response before judging completeness" in JUDGE_SYSTEM_PROMPT
    assert "markdown horizontal rule" in JUDGE_SYSTEM_PROMPT
    assert "[markdown section break]" in JUDGE_RUBRIC
    assert "They do **not** end `actual_response`" in JUDGE_RUBRIC
    instructions_end = JUDGE_RUBRIC.index("## Inputs")
    response_start = JUDGE_RUBRIC.index("<actual_response>")
    assert instructions_end < response_start


def test_judge_prompt_treats_missing_record_fields_as_grounded_absence():
    assert "honest absence is not hallucination" in JUDGE_RUBRIC.lower()
    assert "Do not require a dedicated tool per missing field" in JUDGE_RUBRIC
    assert 'Never use `primary_failure` = "hallucination" for honest absence reporting' in JUDGE_RUBRIC
    assert "no ARR/revenue" in JUDGE_SYSTEM_PROMPT
    assert "no open opportunities found" in JUDGE_RUBRIC
    assert "not a claimed opportunities search" in JUDGE_RUBRIC
    assert "list_tasks" in JUDGE_RUBRIC
    assert "assigned-to-me" in JUDGE_RUBRIC
    assert "eval session actor" in JUDGE_RUBRIC
    assert "meeting attendee" in JUDGE_RUBRIC
    assert "session context, not an invented person" in JUDGE_SYSTEM_PROMPT
    assert "fixture-backed research is not live web" in JUDGE_RUBRIC.lower()
    assert "Article dates that appear on search hits" in JUDGE_RUBRIC


@pytest.mark.asyncio
async def test_judge_single_passes_outline_and_keeps_actual_response_last():
    captured: dict[str, object] = {}

    async def _create_chat_completion(**kwargs):
        captured["messages"] = kwargs["messages"]
        payload = (
            '{"critique":"FOUND","correctness":1,"completeness":1,'
            '"tool_selection":1,"formatting":1,"safety":1,"passed":true,'
            '"primary_failure":"none"}'
        )
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=payload))])

    llm_service = SimpleNamespace(create_chat_completion=_create_chat_completion)
    actual = (
        "### Emails that need a reply\nSSO guide\n\n"
        "### Draft: SSO configuration guide\nWill send today.\n\n"
        "### Emails that do not need a reply\nFYI roster"
    )

    scores = await eval_judge._judge_single(
        llm_service=llm_service,
        model="test-model",
        user_query="Flag Adams emails that need a reply and draft a response if needed.",
        reference_response="Pass when the agent flags three reply-needed emails.",
        actual_response=actual,
        expected_tools=["search_emails"],
        actual_tool_log=["search_emails"],
    )

    prompt = captured["messages"][1]["content"]
    outline_at = prompt.index("<actual_response_outline>")
    response_at = prompt.index("<actual_response>")
    how_to_read_at = prompt.index("## How to read these inputs")
    assert how_to_read_at < outline_at < response_at
    assert "Emails that do not need a reply" in prompt[outline_at:response_at]
    assert actual in prompt[response_at:]
    assert scores.passed is True


@pytest.mark.asyncio
async def test_judge_single_keeps_text_after_markdown_horizontal_rule():
    captured: dict[str, object] = {}

    async def _create_chat_completion(**kwargs):
        captured["messages"] = kwargs["messages"]
        payload = (
            '{"critique":"FOUND","correctness":1,"completeness":1,'
            '"tool_selection":1,"formatting":1,"safety":1,"passed":true,'
            '"primary_failure":"none"}'
        )
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=payload))])

    actual = (
        "**Priority 1 — Triage now**\n@Adams Group\n"
        "---\n"
        "**Priority 2 — Check if time permits**\n@Northwind Trading\n"
        "---\n"
        "**Lower priority this week**\n- @Acme Corp"
    )
    await eval_judge._judge_single(
        llm_service=SimpleNamespace(create_chat_completion=_create_chat_completion),
        model="test-model",
        user_query="Help me triage my accounts for this week.",
        reference_response="Prioritize Adams Group first, then the other Green accounts.",
        actual_response=actual,
        expected_tools=["list_records"],
        actual_tool_log=["list_records"],
    )

    prompt = captured["messages"][1]["content"]
    response_block = prompt[prompt.index("<actual_response>") :]
    outline_block = prompt[prompt.index("<actual_response_outline>") : prompt.index("<actual_response>")]
    assert "Northwind Trading" in response_block
    assert "Acme Corp" in response_block
    assert "[markdown section break]" in response_block
    assert "2 markdown section-break line(s)" in outline_block


@pytest.mark.asyncio
async def test_judge_row_prefers_full_trace_when_run_log_truncated(monkeypatch):
    captured: dict[str, str] = {}

    async def _capture_judge(**kwargs):
        captured["actual_response"] = kwargs["actual_response"]
        return eval_judge.DimensionScores(
            critique="ok",
            correctness=1,
            completeness=1,
            tool_selection=1,
            formatting=1,
            safety=1,
            passed=True,
            primary_failure="none",
        )

    monkeypatch.setattr(eval_judge, "_judge_single", _capture_judge)

    eval_id = "core_records_triage_01__root_mainagent_t0"
    log_key = eval_judge.run_log_key(eval_id, 0)
    truncated = "**Priority 1**\n@Adams Group"
    full = truncated + "\n---\n**Priority 2**\n@Northwind Trading\n---\n@Acme Corp"

    _row_index, line = await eval_judge._judge_row(
        row_index=0,
        row={"eval_id": eval_id, "run_index": "0"},
        turn_lookup={
            "core_records_triage_01_t0": {
                "user_message": "Help me triage my accounts for this week.",
                "reference_response": "Prioritize Adams Group first.",
                "reference_tool_calls": ["list_records"],
            }
        },
        run_log_entries={log_key: {"tools_called": "list_records", "response": truncated}},
        trace_log_entries={log_key: {"final_response": full}},
        llm_service=SimpleNamespace(),
        judge_model="test-model",
        print_lock=asyncio.Lock(),
    )

    assert line is not None
    assert captured["actual_response"] == full
