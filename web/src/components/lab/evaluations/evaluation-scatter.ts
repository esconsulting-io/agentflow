import type { ChartAnnotation, ChartConfig, ChartDatum, ChartMarkerShape, ChartValue } from "@esconsulting-io/acorn-ui-vue";
import type { CandidateStats, ParetoAxis } from "../../../lib/evaluations/analysis.ts";
import { axisValue } from "../../../lib/evaluations/analysis.ts";
import { reasoningChoice } from "../../../lib/evaluations/state.ts";
import { modelProviderStyle } from "../../../lib/model-chart-colors.ts";
import { formatCount, formatRatio, formatSeconds, formatUsd } from "./evaluation-format.ts";

export const paretoAxes = {
  cost: { label: "Cost per attempt", short: "Cost", segment: "Cost", format: formatUsd },
  latency: { label: "Latency p50", short: "Latency p50", segment: "Latency", format: formatSeconds },
  tokens: { label: "Tokens per attempt", short: "Tokens", segment: "Tokens", format: (value: number | null) => formatCount(value) },
} as const satisfies Record<ParetoAxis, { label: string; short: string; segment: string; format: (value: number | null) => string }>;
export const accuracyFormat: Intl.NumberFormatOptions = { style: "percent", maximumFractionDigits: 1 };
export const highlightPalette = [
  ...["sky", "coral", "green", "violet", "amber", "aqua", "berry", "orange", "teal", "orchid", "rose"].map(name => `var(--acorn-chart-category-${name})`),
  "var(--acorn-chart-series-5)",
] as const;
export const otherPaint = "var(--acorn-app-foreground)";
const accuracyId = "accuracy", frontierId = "frontier";
const frontierPaint = "var(--acorn-app-foreground)";
const reasoningStyles = {
  default: { label: "No explicit effort", shape: "circle" },
  disabled: { label: "Reasoning off", shape: "cross" },
  enabled: { label: "Reasoning on", shape: "plus" },
  minimal: { label: "Minimal reasoning", shape: "triangle" },
  low: { label: "Low reasoning", shape: "square" },
  medium: { label: "Medium reasoning", shape: "diamond" },
  high: { label: "High reasoning", shape: "sparkle" },
  xhigh: { label: "Extra High reasoning", shape: "line" },
  max: { label: "Max reasoning", shape: "star" },
} as const satisfies Record<string, { label: string; shape: ChartMarkerShape }>;

function reasoningStyle(reasoning: CandidateStats["reasoning"]) {
  const choice = reasoning ? reasoningChoice(reasoning).trim().toLowerCase() : "default";
  const level = choice === "none" ? "disabled" : choice === "budget" ? "enabled" : choice;
  return Object.hasOwn(reasoningStyles, level)
    ? reasoningStyles[level as keyof typeof reasoningStyles] : reasoningStyles.default;
}

export function plotted(stats: readonly CandidateStats[], axis: ParetoAxis, log: boolean) {
  return stats.flatMap(item => {
    const x = axisValue(item, axis), y = item.accuracy;
    return x === null || y === null || log && x <= 0 ? [] : [{ item, x, y }];
  });
}

export function highlightPaints(stats: readonly CandidateStats[], axis: ParetoAxis, log: boolean, frontier: readonly string[]) {
  const points = plotted(stats, axis, log);
  const ids = new Set(frontier.filter(id => points.some(point => point.item.id === id)));
  const maxY = [...points].sort((a, b) => b.y - a.y || a.x - b.x)[0];
  const maxX = [...points].sort((a, b) => b.x - a.x || b.y - a.y)[0];
  if (maxY) ids.add(maxY.item.id);
  if (maxX) ids.add(maxX.item.id);
  return new Map([...ids].slice(0, highlightPalette.length).map((id, index) => [id, highlightPalette[index]!]));
}

export interface ParetoChartInput {
  stats: readonly CandidateStats[];
  axis: ParetoAxis;
  log: boolean;
  target: number | null;
  frontier: readonly string[];
  selected: string | null;
  label: (position: number) => string;
  paints: ReadonlyMap<string, string>;
  labels?: boolean;
}

export function paretoChart(input: ParetoChartInput) {
  const axis = paretoAxes[input.axis];
  const points = plotted(input.stats, input.axis, input.log).map(point => ({
    ...point,
    label: input.label(point.item.position),
    reasoning: reasoningStyle(point.item.reasoning),
    paint: input.paints.get(point.item.id) ?? otherPaint,
    inspectionRows: [
      { label: "Judged accuracy", value: formatRatio(point.y) },
      { label: axis.short, value: axis.format(point.x) },
      ...(point.item.partial ? [{ label: "Scoring coverage", value: "Partial" }] : []),
    ],
  }));
  const omitted = input.stats.length - points.length;
  const located = new Map(points.map(point => [point.item.id, point]));
  const hasSelection = input.selected !== null && located.has(input.selected);
  const data: ChartDatum[] = points.map(({ item, label, x, y, reasoning, paint, inspectionRows }) => {
    const opacity = hasSelection && item.id !== input.selected ? 0.5 : 0.9;
    return {
      id: item.id, label, x,
      inspectionLabel: label, inspectionRows,
      values: { [accuracyId]: y },
      styles: { [accuracyId]: { marker: {
        shape: reasoning.shape, color: paint, strokeColor: paint, strokeWidth: 1.5,
        radius: 4, hoverRadius: 4, fillOpacity: opacity, strokeOpacity: opacity,
        stroke: "solid",
      } } },
    };
  });
  const frontierRows: ChartDatum[] = input.frontier.flatMap(id => {
    const point = located.get(id);
    return point ? [{
      id: `frontier-${id}`, label: `Frontier · ${point.label}`, x: point.x,
      inspectionLabel: point.label, inspectionRows: point.inspectionRows, values: { [frontierId]: point.y },
    }] : [];
  });
  const lowest = Math.min(1, ...points.map(point => point.y));
  const annotations: ChartAnnotation[] = [
    ...input.target !== null ? [{ kind: "y" as const, y: input.target / 100, label: `Target ${input.target}%` }] : [],
    ...input.labels ? points.filter(point => input.paints.has(point.item.id))
      .map(point => ({ kind: "point" as const, x: point.x, y: point.y, label: point.label })) : [],
  ];
  const config: ChartConfig = {
    xAxis: "number", axes: "both", grid: "horizontal", valueAxisAlign: "start",
    logarithmic: { coordinate: input.log },
    valueDomain: [Math.max(0, Math.min(0.9, Math.floor((lowest - 0.05) * 10) / 10)), 1],
    axisTitles: { x: axis.label, y: "Judged accuracy" },
    annotations,
    tooltip: { shared: false, intersect: true },
    legend: "none", dataTable: "accessible", toolbar: "none",
  };
  const value: ChartValue = {
    series: [
      { id: accuracyId, label: "Judged accuracy", kind: "scatter" },
      { id: frontierId, label: "Frontier", kind: "line", color: frontierPaint, stroke: "solid", markerRadius: 0, strokeWidth: 2 },
    ],
    data: [...data, ...frontierRows],
  };
  const modelLegend = new Map<string, { key: string; label: string; models: {
    id: string; label: string; marker: { paint: string; shape: ChartMarkerShape } | null;
  }[] }>();
  for (const item of input.stats) {
    const provider = modelProviderStyle({ model: item.modelId });
    const group = modelLegend.get(provider.key) ?? { key: provider.key, label: provider.label, models: [] };
    const point = located.get(item.id);
    group.models.push({
      id: item.id,
      label: point?.label ?? input.label(item.position),
      marker: point ? { paint: point.paint, shape: point.reasoning.shape } : null,
    });
    modelLegend.set(provider.key, group);
  }
  const reasoningShapes = new Set(points.map(point => point.reasoning.shape));
  const reasoningLegend = points.some(point => point.reasoning !== reasoningStyles.default)
    ? Object.values(reasoningStyles).filter(item => reasoningShapes.has(item.shape)) : [];
  return {
    value, config, omitted,
    partial: points.some(point => point.item.partial),
    reasoningLegend,
    modelLegend: [...modelLegend.values()].sort((a, b) => a.label.localeCompare(b.label)),
    hasFrontierLine: frontierRows.length > 1,
  };
}
