"""Parallel GPT-5.4 summarization for scenario and executive report sections."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from scripts.eval.failure_report.models import ExecutiveSummary, ScenarioReport
from scripts.eval.judge_client import EvalJudgeLLMClient

logger = logging.getLogger(__name__)

DEFAULT_SUMMARY_MODEL = "openai/gpt-5.4"
SUMMARIZATION_FAILED = "<summarization failed>"

SCENARIO_SYSTEM_PROMPT = """You analyze AgentFlow eval failures by comparing successful and unsuccessful model runs.

You receive:
- The user prompt and expected reference response/tool calls
- Pass rate across models
- Per-model judge verdicts and compact trace digests (tools used, response preview)

Review every model's outcome. Identify why failures happen and how successful runs differ.
Return ONLY valid JSON with this shape:
{
  "issue_summary": "2-4 sentences describing the core failure pattern for this scenario",
  "failure_modes": ["primary_failure labels or themes seen across failing models"],
  "success_pattern": "1-2 sentences on what successful models did differently, or empty string if none passed",
  "actionable_fix": "1 sentence suggesting what to improve in the agent, tools, or eval"
}
"""

EXECUTIVE_SYSTEM_PROMPT = """You write a concise executive summary for an AgentFlow core_100 eval failure report.

You receive aggregate stats and per-scenario summaries. Each scenario has a report_index (1-based).

Write exactly 2 short paragraphs (3-4 sentences each, no more).
- Paragraph 1: hardest areas and overall failure landscape
- Paragraph 2: top root causes and recommended fix priorities

Cite representative scenarios INLINE using [N] where N is report_index,
e.g. "Email workflows fail on completion ([3], [31])."
Include 4-8 such citations spread across both paragraphs. Do not add a separate bullet list of scenarios.

Return ONLY valid JSON:
{
  "paragraphs": ["short paragraph 1 with [N] refs", "short paragraph 2 with [N] refs"]
}
"""


def _extract_json(content: str) -> dict[str, Any]:
    text = content.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1]
        if text.endswith("```"):
            text = text.rsplit("```", 1)[0]
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, ValueError) as exc:
        logger.warning("Summarizer returned malformed JSON: %s", exc)
        return {}
    if not isinstance(parsed, dict):
        logger.warning("Summarizer returned non-object JSON: %r", type(parsed).__name__)
        return {}
    return parsed


def _scenario_user_prompt(report: ScenarioReport) -> str:
    payload = {
        "scenario_id": report.scenario_id,
        "tags": report.tags,
        "user_message": report.user_message,
        "reference_response": report.reference_response,
        "reference_tool_calls": report.reference_tool_calls,
        "pass_count": report.pass_count,
        "total_models": report.total_models,
        "pass_rate": round(report.pass_rate, 3),
        "passing_models": report.passing_models,
        "failing_models": report.failing_models,
        "model_results": [result.to_dict() for result in report.model_results],
    }
    return json.dumps(payload, indent=2)


def _executive_user_prompt(reports: list[ScenarioReport], dataset_id: str, models: list[str]) -> str:
    never_pass = [r.scenario_id for r in reports if r.pass_count == 0]
    low_pass = [r.scenario_id for r in reports if 0 < r.pass_rate <= 0.3]
    payload = {
        "dataset_id": dataset_id,
        "models": models,
        "scenario_count": len(reports),
        "never_pass_scenarios": never_pass,
        "low_pass_scenarios": low_pass,
        "scenario_summaries": [
            {
                "report_index": index,
                "scenario_id": report.scenario_id,
                "pass_rate": round(report.pass_rate, 3),
                "tags": report.tags,
                "user_message": report.user_message[:200],
                "issue_summary": report.issue_summary,
            }
            for index, report in enumerate(reports, start=1)
        ],
    }
    return json.dumps(payload, indent=2)


class FailureReportSummarizer:
    """Run parallel LLM calls to analyze scenario failures."""

    def __init__(
        self,
        *,
        model: str = DEFAULT_SUMMARY_MODEL,
        concurrency: int = 8,
    ) -> None:
        self.model = model
        self.concurrency = max(1, concurrency)
        self._client = EvalJudgeLLMClient()

    async def summarize_scenario(self, report: ScenarioReport) -> ScenarioReport:
        response = await self._client.create_chat_completion(
            model=self.model,
            temperature=0.2,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": SCENARIO_SYSTEM_PROMPT},
                {"role": "user", "content": _scenario_user_prompt(report)},
            ],
        )
        content = response.choices[0].message.content or "{}"
        parsed = _extract_json(content)
        report.issue_summary = str(parsed.get("issue_summary") or "").strip()
        report.llm_analysis = parsed
        return report

    async def summarize_scenarios(self, reports: list[ScenarioReport]) -> list[ScenarioReport]:
        semaphore = asyncio.Semaphore(self.concurrency)
        completed = 0
        total = len(reports)
        lock = asyncio.Lock()

        async def _bounded(report: ScenarioReport) -> ScenarioReport:
            nonlocal completed
            async with semaphore:
                try:
                    result = await self.summarize_scenario(report)
                except Exception as exc:
                    logger.exception("Scenario summarization failed for %s", report.scenario_id)
                    report.issue_summary = SUMMARIZATION_FAILED
                    report.llm_analysis = {"error": str(exc)}
                    result = report
                async with lock:
                    completed += 1
                    status = "ok" if result.issue_summary != SUMMARIZATION_FAILED else "failed"
                    print(f"  [{completed}/{total}] {report.scenario_id} ({status})", flush=True)
                return result

        results = await asyncio.gather(*[_bounded(report) for report in reports], return_exceptions=True)
        finalized: list[ScenarioReport] = []
        for report, result in zip(reports, results, strict=True):
            if isinstance(result, Exception):
                logger.exception("Scenario summarization task failed for %s", report.scenario_id)
                report.issue_summary = SUMMARIZATION_FAILED
                report.llm_analysis = {"error": str(result)}
                finalized.append(report)
            else:
                finalized.append(result)
        return finalized

    async def summarize_executive(
        self,
        reports: list[ScenarioReport],
        *,
        dataset_id: str,
        models: list[str],
    ) -> ExecutiveSummary:
        response = await self._client.create_chat_completion(
            model=self.model,
            temperature=0.3,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": EXECUTIVE_SYSTEM_PROMPT},
                {"role": "user", "content": _executive_user_prompt(reports, dataset_id, models)},
            ],
        )
        content = response.choices[0].message.content or "{}"
        parsed = _extract_json(content)
        paragraphs = [str(item).strip() for item in parsed.get("paragraphs", []) if str(item).strip()]
        return ExecutiveSummary(paragraphs=paragraphs, representative_links=[])
