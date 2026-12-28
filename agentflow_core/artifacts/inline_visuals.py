"""Typed, persisted content for the bundled inline visual artifacts."""

from __future__ import annotations

import json
import sys
from typing import Annotated, ClassVar, Literal, Self
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    RootModel,
    StrictFloat,
    StrictInt,
    field_validator,
    model_validator,
)

from agentflow_core.artifacts.data_views import validate_view_spec
from agentflow_core.artifacts.dataset_views import CHART_KIND_VIEWS
from agentflow_core.artifacts.defaults import get_artifact_default
from agentflow_core.artifacts.timeline_icons import TimelineIcon
from agentflow_core.datasets import DatasetColumn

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

    def view_name(self) -> str:
        return self.view

    @model_validator(mode="after")
    def presentation(self) -> Self:
        validate_view_spec(
            self.view_name(),
            self.title,
            self.__pydantic_extra__,
            self.dataset.rows,
            self.dataset.columns,
            bound_by_ref=self.dataset.source is not None,
            forecast_levels=self.dataset.forecast_levels,
        )
        return self


class DatasetChartContent(DatasetViewContent):
    kind: Literal["line", "bar", "donut", "scatter", "bubble", "heatmap", "waterfall", "beeswarm"]

    def view_name(self) -> str:
        return CHART_KIND_VIEWS[self.kind]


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


class CombinedChartContent(VisualModel):
    kind: Literal["combo"]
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


class ChartContent(RootModel[Annotated[DatasetChartContent | CombinedChartContent, Field(discriminator="kind")]]):
    """One ``chart`` artifact: ``combo`` is the combined chart; every other ``kind`` is a dataset view."""


TrendText = Annotated[str, Field(pattern=r"\S", max_length=120)]


class SparklineContent(VisualModel):
    variant: Literal["standalone", "inline"] = "standalone"
    label: Annotated[str, Field(pattern=r"\S", max_length=32)] | None = None
    change: TrendText | None = None
    period: TrendText | None = None
    source: TrendText | None = None
    values: list[Number] = Field(min_length=1)
    title: str | None = None
    theme: Literal["success", "warning", "error", "processing", "modern"] | None = None

    @model_validator(mode="after")
    def check_presentation(self) -> Self:
        if self.variant == "inline":
            if not self.label or not self.title or not self.title.strip() or len(self.values) < 2:
                raise ValueError("Inline sparklines need a title, a formatted value label and at least two readings")
        elif any(field is not None for field in (self.label, self.change, self.period, self.source)):
            raise ValueError("Sparkline label, change, period and source require the inline variant")
        return self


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


QuizText = Annotated[str, Field(pattern=r"\S")]


class QuizPrompt(VisualModel):
    question: QuizText
    explanation: str | None = None


class QuizOptions(QuizPrompt):
    options: list[QuizText] = Field(min_length=2)

    @field_validator("options")
    @classmethod
    def unique_options(cls, values: list[str]) -> list[str]:
        if len(set(values)) != len(values):
            raise ValueError("Answer options must be distinct")
        return values


class QuizQuestion(QuizOptions):
    # Saved single-choice quizzes predate the type field.
    type: Literal["single_choice"] = "single_choice"
    correct: int = Field(ge=0)

    @model_validator(mode="after")
    def answer_exists(self) -> Self:
        if self.correct >= len(self.options):
            raise ValueError("correct must identify an option by its zero-based index")
        return self


class QuizSelection(QuizOptions):
    type: Literal["multiple_select", "ordering", "matching"]
    correct: list[int] = Field(min_length=1)
    matches: list[QuizText] | None = None

    @model_validator(mode="after")
    def valid_key(self) -> Self:
        count = len(self.options)
        if len(set(self.correct)) != len(self.correct) or any(i < 0 or i >= count for i in self.correct):
            raise ValueError("Supply distinct zero-based answer indices within the options")
        if self.type != "multiple_select" and len(self.correct) != count:
            raise ValueError("Every option must occur exactly once")
        if self.type == "matching":
            if not self.matches or len(self.matches) != count or len(set(self.matches)) != count:
                raise ValueError("Supply one distinct match for each option")
        elif self.matches is not None:
            raise ValueError("Only matching questions have matches")
        return self


class QuizBoolean(QuizPrompt):
    type: Literal["true_false"]
    correct: bool


class QuizTextAnswer(QuizPrompt):
    type: Literal["short_answer", "fill_blank"]
    correct: QuizText


class QuizNumber(QuizPrompt):
    type: Literal["numeric"]
    correct: Number


class QuizContent(VisualModel):
    title: str | None = None
    description: str | None = None
    questions: list[QuizQuestion | QuizSelection | QuizBoolean | QuizTextAnswer | QuizNumber] = Field(min_length=1)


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


def summarize_visual(artifact_type: str, content: dict[str, object]) -> dict[str, object]:
    """Keep replay context compact; full values remain on the saved artifact."""
    default = get_artifact_default(artifact_type)
    if default is None:
        raise RuntimeError(f"Inline visual artifact {artifact_type!r} is not registered")
    title = content.get("title")
    summary: dict[str, object] = {
        "visual_type": artifact_type,
        "title": title if isinstance(title, str) and title.strip() else default.label,
    }
    if isinstance(content.get("kind"), str):
        summary["kind"] = content["kind"]
    dataset = content.get("dataset")
    if isinstance(dataset, dict):
        summary["total_rows"] = dataset["total_rows"]
        summary["columns"] = [column["name"] for column in dataset["columns"]]
    for key in ("items", "locations", "questions", "kpis", "words", "values", "categories"):
        values = content.get(key)
        if isinstance(values, list):
            summary[f"{key}_count"] = len(values)
    return summary
