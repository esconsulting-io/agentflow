"""Characterization of CompletionRequest's baked prompt defaults across operations and caller overrides.

The golden file was recorded from the implementation before ORG-1 split it into per-operation default providers.
"""

import itertools
import json
from pathlib import Path

import pytest

from agentflow_core.batch.models import CompletionRequest

_GOLDEN = json.loads((Path(__file__).parent / "fixtures" / "baked_prompts_golden.json").read_text(encoding="utf-8"))

FIELDS = [
    {"name": "tier", "type": "category", "categories": ["gold", "silver"], "prompt": "Customer tier"},
    {"name": "tags", "type": "category", "categories": ["a", "b"], "category_mode": "multi"},
    {"name": "summary", "type": "summary", "prompt": "One line"},
    {"name": "score", "type": "numeric"},
    {"name": "mood", "type": "sentiment"},
    {"name": "flag", "type": "boolean"},
    {"name": "who", "type": "extraction", "prompt": "Names"},
]
BASES = {
    "plain": {},
    "categories": {"categories": ["billing", "bug"]},
    "categories_multi": {"categories": ["billing", "bug"], "multi_label": True},
    "label_op": {"operation": "label"},
    "severity_op": {"operation": "severity"},
    "summary": {"summary_instructions": "Keep it short"},
    "extraction": {"extraction_instructions": "Pull names"},
    "fields": {"fields": FIELDS},
    "fields_runtime": {"fields": FIELDS, "runtime_categories": {"tier": ["platinum"]}, "include_context": True},
    "sentiment": {"operation": "sentiment"},
    "boolean": {"operation": "boolean"},
    "numeric": {"operation": "numeric"},
    "mixed": {
        "categories": ["x"],
        "summary_instructions": "S",
        "extraction_instructions": "E",
        "fields": FIELDS,
        "operation": "sentiment",
    },
    "template": {"template": "email_category", "categories": ["x"], "operation": "numeric"},
}
OVERRIDES = {
    "none": {},
    "system": {"system_prompt": "Custom system"},
    "user": {"user_prompt_template": "Custom {content}"},
    "format": {"response_format": {"type": "text"}},
}


@pytest.mark.parametrize(
    ("base_name", "override_name"), list(itertools.product(BASES, OVERRIDES)), ids=lambda value: str(value)
)
def test_baked_prompts_match_recorded_defaults(base_name: str, override_name: str) -> None:
    request = CompletionRequest(items=[{"content": "hello"}], **BASES[base_name], **OVERRIDES[override_name])

    assert list(request._build_baked_prompts()) == _GOLDEN[f"{base_name}/{override_name}"]  # noqa: SLF001
