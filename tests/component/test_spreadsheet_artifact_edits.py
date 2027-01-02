"""Protect calculated saved snapshots, exact exports and the shared/native edit boundaries."""

import base64
from copy import deepcopy
import csv
from datetime import datetime, timezone
from io import BytesIO, StringIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

from openpyxl import load_workbook
import pytest

from agentflow_core.artifacts import (
    artifact_review_markers as review_markers,
    reader as artifact_reader,
    writer as service,
)
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.artifacts.catalog import Artifact
from agentflow_core.artifacts.content_edits import editable_artifact_content
from agentflow_core.artifacts.json_contract import canonical_json_hash
from agentflow_core.artifacts.specs import ArtifactContentValidationError
from agentflow_core.bundled.tools.internal.read_artifact import read_artifact
from agentflow_core.bundled.tools.internal.update_artifact import update_artifact
from agentflow_core.database.base import ArtifactData
from agentflow_core.exceptions import ToolError
from agentflow_core.spreadsheets.export import workbook_csv
from agentflow_core.tool_results.result_bounding import tool_result_budget_tokens
from agentflow_core.tools.runtime_context import build_tool_runtime_context


def workbook():
    return {
        "title": "Revenue model",
        "sheets": [
            {
                "name": "Inputs",
                "cells": {
                    "A1": {"value": "Units"},
                    "B1": {"value": 10},
                    "A2": {"value": "Price"},
                    "B2": {"value": 25},
                    "A3": {"value": "=literal data"},
                    "C4": {"value": None, "number_format": "$#,##0.00"},
                    "D1": {"value": 0},
                    "D2": {"value": False},
                },
            },
            {
                "name": "Forecast",
                "cells": {
                    "A1": {"value": "Revenue", "bold": True},
                    "B1": {"formula": "=Inputs!B1*Inputs!B2", "number_format": "$#,##0.00"},
                    "A3": {"formula": "=SEQUENCE(3)"},
                    "B3": {"formula": "=SUM(A3:A5)"},
                },
            },
        ],
    }


async def test_dependent_values_and_spills_are_the_same_in_preview_and_formula_preserving_export():
    saved = await service._prepare_owned_content("spreadsheet", workbook(), previous=None)
    sheets = saved["calculation"]["sheets"]
    assert sheets[1]["cells"]["B1"] == {"value": 250.0, "display": "$250.00"}
    assert [sheets[1]["cells"][f"A{row}"]["value"] for row in (3, 4, 5)] == [1, 2, 3]
    assert sheets[1]["cells"]["B3"]["value"] == 6
    assert sheets[0]["cells"]["A3"]["value"] == "=literal data"
    assert sheets[1]["row_count"] == 5
    assert saved["sheets"][0]["cells"]["C4"]["value"] is None
    assert sheets[0]["row_count"] == 4
    file = BytesIO(base64.b64decode(saved["calculation"]["xlsx_base64"]))
    values = load_workbook(file, data_only=True)
    file.seek(0)
    formulas = load_workbook(file, data_only=False)
    assert values["Forecast"]["B1"].value == 250
    assert values["Forecast"]["B1"].number_format == "$#,##0.00"
    assert formulas["Forecast"]["B1"].value == "=Inputs!B1*Inputs!B2"
    assert formulas["Inputs"]["A3"].data_type == "s"
    assert values["Forecast"]["A5"].value == 3
    assert values["Inputs"]["C4"].value is None
    assert values["Inputs"]["C4"].number_format == "$#,##0.00"
    assert values["Inputs"]["D1"].value == 0
    assert values["Inputs"]["D2"].value is False
    assert "calculation" not in editable_artifact_content("spreadsheet", saved)


async def test_shared_agent_and_native_edits_recalculate_and_failed_candidates_never_write(monkeypatch):
    import agentflow_core.bundled.tools.internal.update_artifact as editor

    initial = await service._prepare_owned_content("spreadsheet", workbook(), previous=None)
    current = ArtifactData(id="art_sheet", conversation_id="conv_sheet", artifact_type="spreadsheet", content=initial)
    writes = []

    async def save(_id, content, *_args, **kwargs):
        transformer = kwargs.get("content_transformer")
        current.content = transformer(current) if transformer else content
        writes.append(deepcopy(current.content))
        return current

    db = SimpleNamespace(
        get_artifact=AsyncMock(return_value=current),
        verify_conversation_access=AsyncMock(return_value=True),
        verify_artifact_mutation_access=AsyncMock(return_value=True),
        update_artifact_content_state_with_system_events=save,
        update_artifact_content_with_system_events=save,
    )
    monkeypatch.setattr(artifact_reader, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(artifact_reader, "ArtifactReadStore", lambda database: database)
    monkeypatch.setattr(service, "ArtifactReadStore", lambda database: database)
    monkeypatch.setattr(service, "ArtifactStore", lambda database: database)
    monkeypatch.setattr(service, "ConversationGrantStore", lambda owner: owner)
    monkeypatch.setattr(service, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(editor, "ConversationGrantStore", lambda owner: owner)
    monkeypatch.setattr(editor, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(
        "agentflow_core.bundled.tools.internal.read_artifact.ConversationGrantStore", lambda owner: owner
    )
    monkeypatch.setattr("agentflow_core.bundled.tools.internal.read_artifact.get_database", AsyncMock(return_value=db))
    catalog = Artifact(
        id="sheet",
        name="spreadsheet",
        description="Workbook",
        label="Spreadsheet",
        icon="table_cells",
        body="",
        default_status="Ready",
        in_progress_status="Calculating",
        updated_at=datetime.now(timezone.utc),
    )
    monkeypatch.setattr(
        "agentflow_core.runtime_resources.artifacts.list_runtime_artifacts", AsyncMock(return_value=[catalog])
    )
    # The write path reads the spreadsheet's catalog entry for its summary and its review-marker version.
    monkeypatch.setattr(service, "get_artifact", AsyncMock(return_value=catalog))
    monkeypatch.setattr(review_markers, "get_artifact", AsyncMock(return_value=catalog))
    runtime = build_tool_runtime_context(
        call_id="call_sheet",
        conversation_id="conv_sheet",
        message_id="part_sheet",
        agent_id="MainAgent",
        user_id="writer",
        result_model="anthropic/claude-sonnet-4-5",
        result_budget_tokens=tool_result_budget_tokens("anthropic/claude-sonnet-4-5"),
    )
    page = await read_artifact(current.id, runtime=runtime)
    assert "calculation" not in page["content"]
    events = [
        item
        async for item in update_artifact(
            current.id,
            page["content_hash"],
            patch={
                "format": "json_patch",
                "operations": [{"op": "replace", "path": "/sheets/0/cells/B2/value", "value": 50}],
            },
            runtime=runtime,
        )
    ]
    assert events[0]["artifact_id"] == current.id
    assert events[0]["content"]["calculation"]["sheets"][1]["cells"]["B1"]["value"] == 500
    assert events[1]["saved"] is True
    result = await read_artifact(current.id, path="/calculation/sheets/1/cells/B1", runtime=runtime)
    assert result["content"]["value"] == 500
    assert list(csv.reader(StringIO(workbook_csv(current.content, sheet_name="Forecast").decode())))[0] == [
        "Revenue",
        "500.0",
    ]
    snapshot = canonical_json_hash(current.content)
    for formula in (
        "=1/0",
        "=UNKNOWN_FUNCTION(1)",
        "=B1",
        '=IF(FALSE,WEBSERVICE("https://example.invalid"),1)',
        '=IF(FALSE,_xlfn.WEBSERVICE("https://example.invalid"),1)',
        '=HYPERLINK("https://example.invalid","Open")',
        "=IF(FALSE,'[remote.xlsx]Sheet1'!A1,1)",
        "=cmd|' /C calc'!A1",
    ):
        with pytest.raises(ToolError, match="Calculation rejected"):
            async for _ in update_artifact(
                current.id,
                snapshot,
                patch={
                    "format": "json_patch",
                    "operations": [{"op": "replace", "path": "/sheets/1/cells/B1/formula", "value": formula}],
                },
                runtime=runtime,
            ):
                pytest.fail("A failed candidate emitted a save or live snapshot")
        assert canonical_json_hash(current.content) == snapshot
        assert len(writes) == 1
    with pytest.raises(ToolError, match="read-only"):
        async for _ in update_artifact(
            current.id,
            snapshot,
            patch={"format": "json_patch", "operations": [{"op": "add", "path": "/calculation", "value": {}}]},
            runtime=runtime,
        ):
            pytest.fail("Agent overwrote calculated output")
    native = editable_artifact_content("spreadsheet", current.content)
    native["sheets"][0]["cells"]["B1"]["value"] = 20
    await ArtifactService.update_artifact_content_for_user(current.id, native, "user-edit", "writer")
    assert current.content["calculation"]["sheets"][1]["cells"]["B1"]["value"] == 1000
    assert len(writes) == 2
    broken = deepcopy(editable_artifact_content("spreadsheet", current.content))
    broken["sheets"][1]["cells"]["B1"]["formula"] = "=1/0"
    with pytest.raises(ArtifactContentValidationError) as failure:
        await ArtifactService.update_artifact_content_for_user(current.id, broken, "user-edit", "writer")
    assert len(writes) == 2
    assert "Calculation rejected" in failure.value.feedback

    # A new tab starts truly blank. Saving or removing it preserves other sheets and cached formulas.
    added = deepcopy(editable_artifact_content("spreadsheet", current.content))
    added["sheets"].append({"name": "Notes", "cells": {}})
    await ArtifactService.update_artifact_content_for_user(current.id, added, "user-edit", "writer")
    book = load_workbook(BytesIO(base64.b64decode(current.content["calculation"]["xlsx_base64"])), data_only=True)
    assert book.sheetnames == ["Inputs", "Forecast", "Notes"]
    assert book["Notes"]["A1"].value is None
    assert book["Forecast"]["B1"].value == 1000

    before = canonical_json_hash(current.content)
    for remaining in ([], added["sheets"][1:]):
        with pytest.raises(ArtifactContentValidationError):
            await ArtifactService.update_artifact_content_for_user(
                current.id, {**added, "sheets": remaining}, "user-edit", "writer"
            )
        assert canonical_json_hash(current.content) == before
    await ArtifactService.update_artifact_content_for_user(current.id, native, "user-edit", "writer")
    assert [sheet["name"] for sheet in current.content["calculation"]["sheets"]] == ["Inputs", "Forecast"]


@pytest.mark.parametrize("output_format", ["xlsx", "csv"])
async def test_header_download_and_agent_materialization_export_the_identical_saved_workbook(
    monkeypatch, output_format
):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from agentflow_core.app.endpoints import artifacts
    from agentflow_core.attachments.artifact_export import _build_from_artifact
    from agentflow_core.spreadsheets.export import CSV_CONTENT_TYPE, XLSX_CONTENT_TYPE
    from tests.fixtures.principals import authenticated_principal_fixture

    saved = await service._prepare_owned_content("spreadsheet", workbook(), previous=None)
    current = ArtifactData(
        id="art_sheet_download",
        conversation_id="conv_sheet",
        artifact_type="spreadsheet",
        content=saved,
        state={},
        created_by_part_id="part_sheet",
        updated_by_part_id="part_sheet",
    )
    monkeypatch.setattr(artifact_reader.ArtifactReader, "get_artifact", AsyncMock(return_value=current))
    monkeypatch.setattr(artifacts, "require_conversation_access", AsyncMock(return_value=True))
    app = FastAPI()
    app.include_router(artifacts.router)
    app.dependency_overrides[artifacts.get_current_user] = lambda: authenticated_principal_fixture(
        user_id="sheet-reader", tenant_name="tenant-a"
    )
    params = {"format": output_format}
    if output_format == "csv":
        params["sheet_name"] = "Forecast"
    with TestClient(app) as client:
        response = client.get(f"/artifacts/{current.id}/download", params=params)
        assert response.status_code == 200
        if output_format == "xlsx":
            assert response.headers["content-type"] == XLSX_CONTENT_TYPE
            assert response.content == base64.b64decode(saved["calculation"]["xlsx_base64"])
        else:
            assert response.headers["content-type"] == f"{CSV_CONTENT_TYPE}; charset=utf-8"
            rows = list(csv.reader(StringIO(response.text)))
            assert rows[0] == ["Revenue", "250.0"]
            assert rows[1] == ["", ""]
            assert [float(row[0]) for row in rows[2:]] == [1, 2, 3]
            assert float(rows[2][1]) == 6
            assert [row[1] for row in rows[3:]] == ["", ""]
            missing = client.get(f"/artifacts/{current.id}/download?format=csv")
            assert missing.status_code == 400
            assert missing.json()["detail"] == (
                "CSV exports one worksheet. Supply sheet_name for a multi-sheet workbook."
            )
            unknown = client.get(f"/artifacts/{current.id}/download?format=csv&sheet_name=forecast")
            assert unknown.status_code == 400
            assert unknown.json()["detail"] == "Worksheet 'forecast' does not exist in the saved workbook."
            assert client.get(f"/artifacts/{current.id}/download?format=csv&sheet_name=").status_code == 422
            wrong_format = client.get(f"/artifacts/{current.id}/download?format=xlsx&sheet_name=Forecast")
            assert wrong_format.status_code == 400
            assert wrong_format.json()["detail"] == "sheet_name is only supported for spreadsheet CSV exports"
            current.content = deepcopy(saved)
            current.content["calculation"]["sheets"][0]["row_count"] = "INTERNAL_SNAPSHOT_DETAIL"
            malformed = client.get(f"/artifacts/{current.id}/download", params=params)
            assert malformed.status_code == 400
            assert malformed.json()["detail"] == "Spreadsheet has no valid calculated snapshot"
            current.content = saved
        assert client.get(f"/artifacts/{current.id}/download?format=exe").status_code == 422
        current.artifact_type = "report"
        invalid = client.get(f"/artifacts/{current.id}/download", params=params)
        assert invalid.status_code == 400
        assert invalid.json()["detail"] == f"{output_format.upper()} export requires a spreadsheet artifact"
    current.artifact_type = "spreadsheet"
    payload, filename, media_type, kind = await _build_from_artifact(
        current.id,
        output_format,
        conversation_id=current.conversation_id,
        tenant="tenant-a",
        sheet_name="Forecast" if output_format == "csv" else None,
    )
    assert payload == response.content
    assert filename == ("Revenue-model-Forecast.csv" if output_format == "csv" else "Revenue-model.xlsx")
    assert media_type == (CSV_CONTENT_TYPE if output_format == "csv" else XLSX_CONTENT_TYPE)
    assert kind == "spreadsheet"

    if output_format == "csv":
        with pytest.raises(ToolError, match="Supply sheet_name"):
            await _build_from_artifact(current.id, "csv", conversation_id=current.conversation_id, tenant="tenant-a")
        single_input = workbook()
        single_input["sheets"] = single_input["sheets"][:1]
        single_input["sheets"][0]["cells"]["A4"] = {"value": 'Comma, "quote"\nSão Paulo'}
        single = await service._prepare_owned_content("spreadsheet", single_input, previous=None)
        rows = list(csv.reader(StringIO(workbook_csv(single).decode())))
        assert rows[0] == ["Units", "10.0", "", "0.0"]
        assert rows[1] == ["Price", "25.0", "", "False"]
        assert rows[2] == ["'=literal data", "", "", ""]
        assert rows[3] == ['Comma, "quote"\nSão Paulo', "", "", ""]
