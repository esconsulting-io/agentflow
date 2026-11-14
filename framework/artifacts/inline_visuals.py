"""Typed, persisted content for the bundled inline visual artifacts."""

from __future__ import annotations

import json
import sys
from typing import Annotated, ClassVar, Literal, Self
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictFloat, StrictInt, field_validator, model_validator

from framework.artifacts.data_views import validate_view_spec
from framework.artifacts.defaults import get_artifact_default
from framework.artifacts.timeline_icons import TimelineIcon
from framework.tools.datasets import DatasetColumn

Number = Annotated[StrictInt | StrictFloat, Field(ge=-sys.float_info.max, le=sys.float_info.max)]
Text = Annotated[str, Field(min_length=1)]


class VisualModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class DatasetSource(VisualModel):
    cache_id: str = Field(pattern=r"^cr_[A-Za-z0-9_-]+$")
    tool_name: Text
    tool_call_id: Text


class PartialPeriods(VisualModel):
    column: Text
    values: list[str]


class VisualDataset(VisualModel):
    rows: list[dict[str, JsonValue]]
    columns: list[DatasetColumn]
    total_rows: int = Field(ge=0)
    truncated: bool
    partial_periods: PartialPeriods | None = None
    note: str | None = None
    created_at: str | None = None
    source: DatasetSource | None = None
    forecast_levels: list[int] | None = None

    @model_validator(mode="after")
    def complete_snapshot(self) -> Self:
        if self.total_rows != len(self.rows):
            raise ValueError("A visual snapshot must retain all dataset rows")
        return self


class DatasetViewContent(VisualModel):
    # validate_view_spec owns the presentation vocabulary; the extra fields carry it as typed JSON.
    model_config = ConfigDict(extra="allow", strict=True, allow_inf_nan=False)
    __pydantic_extra__: dict[str, JsonValue] = Field(init=False)
    view: ClassVar[str]
    title: str | None = None
    dataset: VisualDataset

    @model_validator(mode="after")
    def presentation(self) -> Self:
        validate_view_spec(
            self.view,
            self.title,
            self.__pydantic_extra__,
            self.dataset.rows,
            self.dataset.columns,
            bound_by_ref=self.dataset.source is not None,
            forecast_levels=self.dataset.forecast_levels,
        )
        return self


class LineChartContent(DatasetViewContent):
    view = "line_chart"


class BarChartContent(DatasetViewContent):
    view = "bar_chart"


class DonutChartContent(DatasetViewContent):
    view = "donut_chart"


class ScatterChartContent(DatasetViewContent):
    view = "scatter_chart"


class BubbleChartContent(DatasetViewContent):
    view = "bubble_chart"


class HeatmapChartContent(DatasetViewContent):
    view = "heatmap_chart"


class WaterfallChartContent(DatasetViewContent):
    view = "waterfall_chart"


class BeeswarmChartContent(DatasetViewContent):
    view = "beeswarm_chart"


class TableContent(DatasetViewContent):
    view = "table"


class MetricContent(DatasetViewContent):
    view = "metric"


class ChartSeries(VisualModel):
    name: Annotated[str, Field(min_length=1, max_length=120)]
    type: Literal["bar", "line", "area"]
    data: list[Annotated[Number, Field(ge=-9_007_199_254_740_991, le=9_007_199_254_740_991)] | None]

    @model_validator(mode="after")
    def observed_series(self) -> Self:
        if not self.name.strip() or not any(value is not None for value in self.data):
            raise ValueError("A chart series needs a nonblank name and at least one observed value")
        return self


class ChartContent(VisualModel):
    title: Annotated[str, Field(min_length=1, max_length=120)]
    unit: Annotated[str, Field(min_length=1, max_length=24)] | None = None
    categories: list[Annotated[str, Field(min_length=1, max_length=120)]] = Field(min_length=1, max_length=100)
    series: list[ChartSeries] = Field(min_length=1, max_length=6)
    stacked: bool = False

    @field_validator("title", "unit")
    @classmethod
    def nonblank_text(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("Chart labels must not be blank")
        return value

    @field_validator("categories")
    @classmethod
    def nonblank_categories(cls, values: list[str]) -> list[str]:
        if any(not value.strip() for value in values):
            raise ValueError("Chart category labels must not be blank")
        return values

    @model_validator(mode="after")
    def aligned_series(self) -> Self:
        if len(set(self.categories)) != len(self.categories):
            raise ValueError("Chart categories must be unique")
        if len({series.name for series in self.series}) != len(self.series):
            raise ValueError("Chart series names must be unique")
        if any(len(series.data) != len(self.categories) for series in self.series):
            raise ValueError("Every series needs one value per category")
        if self.stacked and any(
            series.type != "bar" or any(value is None or value < 0 for value in series.data) for series in self.series
        ):
            raise ValueError("Only complete nonnegative all-bar charts may be stacked")
        if len(json.dumps(self.model_dump(), ensure_ascii=False).encode()) > 65_536:
            raise ValueError("Combined chart content cannot exceed 64 KiB")
        return self


class SparklineContent(VisualModel):
    values: list[Number] = Field(min_length=1)
    title: str | None = None
    theme: Literal["success", "warning", "error", "processing", "modern"] | None = None


class TimelineItem(VisualModel):
    title: Text
    icon: TimelineIcon | None = None
    description: str | None = None
    date: str | None = None
    status: Literal["completed", "current", "upcoming", "error"] | None = None
    tags: list[str] | None = None


class TimelineContent(VisualModel):
    title: str | None = None
    items: list[TimelineItem] = Field(min_length=1)


class Coordinates(VisualModel):
    lat: Number = Field(ge=-90, le=90)
    lng: Number = Field(ge=-180, le=180)


class MapLocation(VisualModel):
    name: Text
    address: str | None = None
    description: str | None = None
    distance: str | None = None
    type: Literal["default", "office", "home", "store", "school"] | None = None
    lat: Number | None = Field(default=None, ge=-90, le=90)
    lng: Number | None = Field(default=None, ge=-180, le=180)

    @model_validator(mode="after")
    def paired_coordinates(self) -> Self:
        if (self.lat is None) != (self.lng is None):
            raise ValueError("A location needs both lat and lng, or neither")
        return self


class MapContent(VisualModel):
    title: str | None = None
    subtitle: str | None = None
    center: Coordinates | None = None
    locations: list[MapLocation] = Field(min_length=1)


class QuizQuestion(VisualModel):
    question: Text
    options: list[Text] = Field(min_length=2)
    correct: int = Field(ge=0)
    explanation: str | None = None

    @model_validator(mode="after")
    def answer_exists(self) -> Self:
        if self.correct >= len(self.options):
            raise ValueError("correct must identify an option by its zero-based index")
        return self


class QuizContent(VisualModel):
    title: str | None = None
    description: str | None = None
    questions: list[QuizQuestion] = Field(min_length=1)


class Kpi(VisualModel):
    title: Text
    value: Number
    unit: str | None = None
    change: Number | None = None
    trend: Literal["up", "down", "stable"] | None = None
    period: str | None = None
    description: str | None = None
    target: Number | None = None
    type: Literal["revenue", "users", "performance", "time", "achievement", "default"] | None = None


class KpiCardContent(VisualModel):
    kpis: list[Kpi] = Field(min_length=1)


class CloudWord(VisualModel):
    text: Text
    weight: Number | None = Field(default=None, gt=0)
    color: str | None = None
    category: str | None = None


class WordCloudContent(VisualModel):
    title: str | None = None
    description: str | None = None
    words: list[CloudWord] = Field(min_length=1)
    showLegend: bool = True
    colorScheme: Literal["blue", "rainbow", "sentiment", "category"] = "blue"


class YouTubeVideoContent(VisualModel):
    videoId: str = Field(pattern=r"^[A-Za-z0-9_-]{11}$")
    title: str | None = None
    channel: str | None = None
    thumbnail: str | None = None

    @model_validator(mode="after")
    def safe_thumbnail(self) -> Self:
        if self.thumbnail is not None:
            url = urlsplit(self.thumbnail)
            if url.scheme != "https" or not url.hostname or url.username or url.password:
                raise ValueError("thumbnail must be an HTTPS thumbnail URL without credentials")
        return self


def summarize_visual(kind: str, content: dict[str, object]) -> dict[str, object]:
    """Keep replay context compact; full values remain on the saved artifact."""
    default = get_artifact_default(kind)
    if default is None:
        raise RuntimeError(f"Inline visual artifact {kind!r} is not registered")
    title = content.get("title")
    summary: dict[str, object] = {
        "visual_type": kind,
        "title": title if isinstance(title, str) and title.strip() else default.label,
    }
    dataset = content.get("dataset")
    if isinstance(dataset, dict):
        summary["total_rows"] = dataset["total_rows"]
        summary["columns"] = [column["name"] for column in dataset["columns"]]
    for key in ("items", "locations", "questions", "kpis", "words", "values", "categories"):
        values = content.get(key)
        if isinstance(values, list):
            summary[f"{key}_count"] = len(values)
    return summary
