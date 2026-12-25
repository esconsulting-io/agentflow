"""Owner-derived values must be prepared for both authored and native content saves."""

from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from pydantic import BaseModel, ConfigDict
import pytest

from agentflow_core.artifacts import defaults, specs, writer as service
from agentflow_core.artifacts.catalog import Artifact
from agentflow_core.artifacts.content_edits import editable_artifact_content
from agentflow_core.database.base import ArtifactData


@pytest.mark.parametrize("llm_authored", [True, False])
async def test_owner_preparation_recomputes_read_only_fields_and_rejects_native_candidates_before_write(
    monkeypatch, llm_authored
):
    class Document(BaseModel):
        model_config = ConfigDict(extra="forbid")
        text: str
        source_id: str
        word_count: int | None = None

    async def prepare(content):
        assert "word_count" not in content
        assert content["source_id"] == "source"
        if not content["text"]:
            raise ValueError("Document must have text")
        return {**content, "word_count": len(content["text"].split())}

    kind = "prepared_document_test"
    monkeypatch.setitem(
        defaults._DEFAULTS,
        kind,
        replace(
            defaults.get_artifact_default("report"),
            name=kind,
            llm_authored=llm_authored,
            supports_streaming=False,
            content_preparer=prepare,
            derived_content_keys=frozenset({"word_count"}),
            server_managed_content_keys=frozenset({"source_id"}),
        ),
    )
    monkeypatch.setitem(specs._CONTENT_SCHEMAS, kind, Document)
    created = await service._validate_content_for_persistence(
        None, kind, {"text": "one two three", "source_id": "source"}, conversation_id="conv_prepared", previous=None
    )
    assert created == {"text": "one two three", "source_id": "source", "word_count": 3}
    assert editable_artifact_content(kind, created) == ({"text": "one two three"} if llm_authored else created)
    current = ArtifactData(id="art_prepared", conversation_id="conv_prepared", artifact_type=kind, content=created)
    writes = []

    async def save(_id, content, *_args, **_kwargs):
        writes.append(content)
        current.content = content
        return current

    database = SimpleNamespace(
        get_artifact=AsyncMock(return_value=current),
        verify_conversation_access=AsyncMock(return_value=True),
        verify_artifact_mutation_access=AsyncMock(return_value=True),
        update_artifact_content_with_system_events=save,
    )
    monkeypatch.setattr(service, "ArtifactReadStore", lambda database: database)
    monkeypatch.setattr(service, "ArtifactStore", lambda database: database)
    monkeypatch.setattr(service, "ConversationGrantStore", lambda owner: owner)
    monkeypatch.setattr(service, "get_database", AsyncMock(return_value=database))
    catalog = Artifact(
        id="prepared_type",
        name=kind,
        description="Prepared document",
        label="Document",
        icon="table_cells",
        body="",
        default_status="Ready",
        in_progress_status="Preparing",
        updated_at=datetime.now(timezone.utc),
    )
    monkeypatch.setattr(service, "get_artifact", AsyncMock(return_value=catalog))
    saved = await service.ArtifactWriter.update_artifact_content_for_user(
        current.id, {"text": "four five", "word_count": 999}, "user-edit", "writer"
    )
    assert saved.content == {"text": "four five", "source_id": "source", "word_count": 2}
    with pytest.raises(specs.ArtifactContentValidationError) as failure:
        await service.ArtifactWriter.update_artifact_content_for_user(current.id, {"text": ""}, "user-edit", "writer")
    assert failure.value.feedback == ": Document must have text"
    assert writes == [{"text": "four five", "source_id": "source", "word_count": 2}]
    assert current.content == writes[0]


@pytest.mark.parametrize("extra_actual", [False, True])
async def test_forecast_roles_without_bands_reject_missing_or_ambiguous_actual_anchor(extra_actual):
    from agentflow_core.artifacts.authored_content import AuthoredArtifactContent, AuthoredArtifactValidationError

    series = [
        {"key": "actual", "label": "Actual", "role": "actual"},
        {"key": "forecast", "label": "Forecast", "role": "forecast"},
    ]
    rows = [{"date": "2026-11-01", "actual": None, "forecast": 2}]
    expected = "must start at the last 'actual' row"
    if extra_actual:
        series.append({"key": "another_actual", "label": "Other actual", "role": "actual"})
        rows = [{"date": "2026-11-01", "actual": 2, "another_actual": 2, "forecast": 2}]
        expected = "can have only one actual series"
    author = AuthoredArtifactContent("conv_forecast_roles")
    with pytest.raises(AuthoredArtifactValidationError, match=expected):
        await author.prepare("chart", {"kind": "line", "label_key": "date", "series": series, "rows": rows})

    # A forecast-only chart is valid: it has no actual series to connect to.
    saved = await author.prepare("chart", {"kind": "line", "label_key": "date", "series": [series[1]], "rows": rows})
    assert saved["dataset"]["rows"] == rows


async def test_visual_snapshots_rebind_only_authorized_sources_and_preserve_presentation_edits(monkeypatch):
    """A saved visual cannot accept forged data/provenance or discard forecast obligations on an edit."""
    from copy import deepcopy

    from agentflow_core.artifacts import authored_content
    from agentflow_core.artifacts.authored_content import AuthoredArtifactContent, AuthoredArtifactValidationError
    from agentflow_core.artifacts.specs import normalize_artifact_content
    from agentflow_core.dataset_store import ResolvedDataset
    from agentflow_core.datasets import Dataset, DatasetColumn

    rows = [{"date": "2026-11-01", "actual": 2, "forecast": 2, "lo80": 1, "hi80": 4}]
    dataset = ResolvedDataset(
        cache_id="cr_0123456789ab",
        tool_name="forecast_timeseries",
        tool_call_id="call_forecast",
        created_at=datetime(2026, 11, 6, tzinfo=timezone.utc),
        dataset=Dataset(rows=rows, columns=[DatasetColumn(name=key, type_family=None) for key in rows[0]]),
        truncated=False,
        partial_periods=None,
        note="Forecast",
        forecast_levels=[80],
    )
    resolver = AsyncMock(
        side_effect=lambda cid, cache_id: dataset if cid == "conv_owned" and cache_id == dataset.cache_id else None
    )
    monkeypatch.setattr(authored_content, "resolve_dataset", resolver)
    author = AuthoredArtifactContent("conv_owned")
    presentation = {
        "label_key": "date",
        "series": [
            {"key": "actual", "label": "Actual", "role": "actual"},
            {"key": "forecast", "label": "Forecast", "role": "forecast"},
        ],
        "bands": [{"for": "forecast", "lower": "lo80", "upper": "hi80", "label": "80% interval"}],
    }
    saved = normalize_artifact_content(
        "chart", await author.prepare("chart", {"kind": "line", **presentation, "ref": dataset.cache_id})
    )
    assert saved["dataset"]["rows"] == rows
    assert saved["dataset"]["forecast_levels"] == [80]
    assert saved["dataset"]["source"] == {
        "cache_id": dataset.cache_id,
        "tool_name": "forecast_timeseries",
        "tool_call_id": "call_forecast",
    }
    editable = editable_artifact_content("chart", saved)
    assert "dataset" not in editable and "rows" not in editable
    renamed = await author.prepare("chart", {**editable, "title": "Outlook"}, previous=saved)
    assert renamed["dataset"] == saved["dataset"]
    assert renamed["title"] == "Outlook"
    resolver.assert_awaited_once_with("conv_owned", dataset.cache_id)
    with pytest.raises(AuthoredArtifactValidationError, match="forecast"):
        await author.prepare(
            "chart",
            {"kind": "line", "label_key": "date", "series": [{"key": "actual", "label": "Actual"}]},
            previous=saved,
        )
    with pytest.raises(AuthoredArtifactValidationError, match="snapshots cannot be authored"):
        await author.prepare("chart", {"kind": "line", **presentation, "dataset": saved["dataset"]})
    forged = deepcopy(saved["dataset"])
    forged["source"]["cache_id"] = "cr_ffffffffffff"
    with pytest.raises(AuthoredArtifactValidationError, match="snapshots cannot be authored"):
        await author.prepare("chart", {"kind": "line", **presentation, "dataset": forged}, previous=saved)
    with pytest.raises(AuthoredArtifactValidationError, match="not a dataset issued"):
        await AuthoredArtifactContent("conv_foreign").prepare(
            "chart", {"kind": "line", **presentation, "ref": dataset.cache_id}
        )
    replacement = await author.prepare(
        "chart",
        {
            "kind": "line",
            "rows": [{"period": "Nov", "value": 0}],
            "label_key": "period",
            "series": [{"key": "value", "label": "Value"}],
        },
        previous=saved,
    )
    assert replacement["dataset"]["rows"] == [{"period": "Nov", "value": 0}]
    assert replacement["dataset"]["source"] is None

    editable = editable_artifact_content("chart", replacement)
    assert "dataset" not in editable
    assert editable["rows"] == [{"period": "Nov", "value": 0}]
    corrected = await author.prepare(
        "chart", {**editable, "rows": [{"period": "Nov", "value": 7}]}, previous=replacement
    )
    assert corrected["dataset"]["rows"] == [{"period": "Nov", "value": 7}]
    assert corrected["dataset"]["source"] is None

    long_rows = [{"period": f"p{index:04}", "value": index} for index in range(2001)]
    long_source = replace(
        dataset,
        cache_id="cr_abcdef012345",
        forecast_levels=None,
        dataset=Dataset(
            rows=long_rows, columns=[DatasetColumn(name=key, type_family=None) for key in ("period", "value")]
        ),
    )
    resolver.side_effect = lambda cid, cache_id: (
        long_source if cid == "conv_owned" and cache_id == long_source.cache_id else None
    )
    long_presentation = {"label_key": "period", "series": [{"key": "value", "label": "Value"}]}
    long_saved = normalize_artifact_content(
        "chart", await author.prepare("chart", {"kind": "line", **long_presentation, "ref": long_source.cache_id})
    )
    assert long_saved["dataset"]["rows"] == long_rows
    with pytest.raises(AuthoredArtifactValidationError, match="2000"):
        await author.prepare("chart", {"kind": "line", **long_presentation, "rows": long_rows})

    current = ArtifactData(
        id="art_visual",
        conversation_id="conv_owned",
        artifact_type="chart",
        content=saved,
        updated_at=datetime(2026, 11, 6, tzinfo=timezone.utc),
    )
    save = AsyncMock(
        side_effect=lambda _id, content, *_args, **_kwargs: current.model_copy(update={"content": content})
    )
    database = SimpleNamespace(
        get_artifact=AsyncMock(return_value=current),
        verify_artifact_mutation_access=AsyncMock(return_value=True),
        update_artifact_content_with_system_events=save,
    )
    monkeypatch.setattr(service, "ArtifactReadStore", lambda database: database)
    monkeypatch.setattr(service, "ArtifactStore", lambda database: database)
    monkeypatch.setattr(service, "ConversationGrantStore", lambda owner: owner)
    monkeypatch.setattr(service, "get_database", AsyncMock(return_value=database))
    catalog = Artifact(
        id="visual_type",
        name="chart",
        description="Trend",
        label="Trend",
        icon="show_chart",
        body="",
        default_status="Ready",
        in_progress_status="",
        updated_at=current.updated_at,
    )
    monkeypatch.setattr(service, "get_artifact", AsyncMock(return_value=catalog))
    for candidate in (
        {**presentation, "dataset": forged},
        {**presentation, "rows": rows},
        {**presentation, "ref": dataset.cache_id},
        {**presentation, "source": forged["source"]},
    ):
        with pytest.raises(service.ArtifactContentPermissionError):
            await service.ArtifactWriter.update_artifact_content_for_user(current.id, candidate, "part", "writer")
    save.assert_not_awaited()
    result = await service.ArtifactWriter.update_artifact_content_for_user(
        current.id, {"kind": "line", **presentation, "title": "Reviewed"}, "part", "writer"
    )
    assert result.content["dataset"] == saved["dataset"]
    assert result.content["title"] == "Reviewed"
    assert save.await_args.kwargs["expected_updated_at"] == current.updated_at.isoformat()
    assert save.await_args.kwargs["preserve_content_keys"] == ("dataset",)


async def test_ref_bound_line_members_snapshot_their_columns_and_keep_the_row_limit(monkeypatch):
    """Member columns are read from the bound dataset, and a chart drawing them is never density-rendered."""
    from agentflow_core.artifacts import authored_content
    from agentflow_core.artifacts.authored_content import AuthoredArtifactContent, AuthoredArtifactValidationError
    from agentflow_core.artifacts.specs import normalize_artifact_content
    from agentflow_core.dataset_store import ResolvedDataset
    from agentflow_core.datasets import Dataset, DatasetColumn

    def source(cache_id: str, rows: list[dict]) -> ResolvedDataset:
        return ResolvedDataset(
            cache_id=cache_id,
            tool_name="get_curves",
            tool_call_id="call_curves",
            created_at=datetime(2026, 11, 6, tzinfo=timezone.utc),
            dataset=Dataset(rows=rows, columns=[DatasetColumn(name=key, type_family=None) for key in rows[0]]),
            truncated=False,
            partial_periods=None,
            note=None,
            forecast_levels=None,
        )

    short = source(
        "cr_0123456789ab",
        [
            {"x": "p1", "mean": 2, "row_1": 1, "row_2": None},
            *[{"x": f"p{index}", "mean": index, "row_1": index - 1, "row_2": index + 1} for index in range(2, 5)],
        ],
    )
    long = source(
        "cr_abcdef012345",
        [{"x": f"p{index:04}", "mean": index, "row_1": index, "row_2": index} for index in range(2001)],
    )
    sources = {short.cache_id: short, long.cache_id: long}
    monkeypatch.setattr(
        authored_content,
        "resolve_dataset",
        AsyncMock(side_effect=lambda cid, cache_id: sources.get(cache_id) if cid == "conv_owned" else None),
    )
    author = AuthoredArtifactContent("conv_owned")
    plain = {"label_key": "x", "series": [{"key": "mean", "label": "Mean"}]}
    members = [{"for": "mean", "keys": ["row_1", "row_2"], "label": "Individual rows"}]

    saved = normalize_artifact_content(
        "chart", await author.prepare("chart", {"kind": "line", **plain, "members": members, "ref": short.cache_id})
    )
    assert saved["members"] == members
    assert saved["dataset"]["rows"] == short.dataset.rows

    with pytest.raises(AuthoredArtifactValidationError, match="Unknown field 'row_3'"):
        await author.prepare(
            "chart",
            {"kind": "line", **plain, "members": [{**members[0], "keys": ["row_1", "row_3"]}], "ref": short.cache_id},
        )
    density = normalize_artifact_content(
        "chart", await author.prepare("chart", {"kind": "line", **plain, "ref": long.cache_id})
    )
    assert len(density["dataset"]["rows"]) == 2001
    with pytest.raises(AuthoredArtifactValidationError, match="2000"):
        await author.prepare("chart", {"kind": "line", **plain, "members": members, "ref": long.cache_id})
