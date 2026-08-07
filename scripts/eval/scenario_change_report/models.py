"""Data models for eval scenario change summary PDFs."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class ScenarioChange:
    """Before/after text for one scenario update."""

    scenario_id: str
    explanation: str
    prompt_before: str
    prompt_after: str
    reference_before: str
    reference_after: str
    pr_ref: str = ""
    changed_at: str = ""


@dataclass
class ChangeReport:
    """Collection of scenario changes rendered into one PDF."""

    title: str
    subtitle: str
    scenarios: list[ScenarioChange] = field(default_factory=list)


def merge_reports(reports: list[ChangeReport], *, title: str, subtitle: str) -> ChangeReport:
    """Combine multiple batch reports into one ordered document."""
    scenarios: list[ScenarioChange] = []
    for report in reports:
        scenarios.extend(report.scenarios)
    return ChangeReport(title=title, subtitle=subtitle, scenarios=scenarios)
