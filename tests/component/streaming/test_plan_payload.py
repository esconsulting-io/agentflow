#!/usr/bin/env python3
"""
Tests for progressive draft_plan payload extraction utilities.
"""

import os
import sys

import pytest

pytestmark = [
    pytest.mark.core,
    pytest.mark.unit,
]

current_dir = os.path.dirname(os.path.abspath(__file__))
parent_dir = os.path.dirname(os.path.dirname(os.path.dirname(current_dir)))
if parent_dir not in sys.path:
    sys.path.insert(0, parent_dir)

from framework.streaming.plan_payload import (  # noqa: E402
    compute_plan_render_meta,
    parse_partial_draft_plan_xml,
)


class TestParsePartialDraftPlanXml:
    def test_extracts_closed_title_and_step_blocks(self):
        xml_fragment = (
            "<draft_plan>"
            "<title>Launch plan</title>"
            "<summary>Ship in phases</summary>"
            "<steps>"
            "<step><id>step_1</id><content>Scope work</content><status>in_progress</status></step>"
            "</steps>"
        )

        parsed = parse_partial_draft_plan_xml(xml_fragment)
        assert parsed["title"] == "Launch plan"
        assert parsed["summary"] == "Ship in phases"
        assert isinstance(parsed.get("steps"), list)
        assert parsed["steps"][0]["id"] == "step_1"
        assert parsed["steps"][0]["content"] == "Scope work"
        assert parsed["steps"][0]["status"] == "in_progress"

    def test_ignores_incomplete_inner_step_content(self):
        xml_fragment = (
            "<draft_plan>"
            "<title>Launch plan</title>"
            "<steps><step><content>Scope work"
        )

        parsed = parse_partial_draft_plan_xml(xml_fragment)
        assert parsed == {"title": "Launch plan"}

    def test_ignores_non_contract_section_shapes(self):
        xml_fragment = (
            "<draft_plan>"
            "<title>Launch plan</title>"
            "<section><title>Legacy section</title><description>Ignore this</description></section>"
            "</draft_plan>"
        )

        parsed = parse_partial_draft_plan_xml(xml_fragment)
        assert parsed == {"title": "Launch plan"}


class TestComputePlanRenderMeta:
    def test_counts_header_and_steps_as_renderable_units(self):
        has_renderable, unit_count, unit_type = compute_plan_render_meta(
            {
                "title": "Launch plan",
                "steps": [
                    {"id": "step_1", "content": "Scope", "status": "pending", "order": 0},
                    {"id": "step_2", "content": "Build", "status": "pending", "order": 1},
                ],
            }
        )

        assert has_renderable is True
        assert unit_count == 3
        assert unit_type == "item"
