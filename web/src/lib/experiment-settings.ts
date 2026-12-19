import type { AgentRuntimeOverrides } from "./responses/agents.ts";
import { samplingFields } from "./agents/config.ts";
import { reasoningChoice, reasoningChoiceLabel } from "./agents/reasoning.ts";
import { formatModelName } from "./model-display.ts";
import type { ExperimentCandidate, ExperimentResource } from "./experiments.ts";

export type ComparedRun = Pick<ExperimentCandidate, "id" | "name" | "available" | "runtimeDefaults" | "overrides">;
export const runtimeRows = [
  { wire: "model", label: "Model" },
  { wire: "reasoning", label: "Reasoning effort" },
] as const;
export const advancedRows = samplingFields;

export function comparedRuntime(run: ComparedRun, runtime: AgentRuntimeOverrides | null | undefined) {
  return Object.assign({}, runtime, ...[run.runtimeDefaults, run.overrides].map(settings =>
    Object.fromEntries(Object.entries(settings ?? {}).filter(([, value]) => value != null)))) as AgentRuntimeOverrides;
}

export function runModelDescription(run: ComparedRun) {
  const model = run.overrides?.model ?? run.runtimeDefaults?.model;
  const description = model ? formatModelName(model) : "Agent default";
  const effort = reasoningChoice(run.overrides?.reasoning);
  return effort ? `${description} · ${reasoningChoiceLabel(effort)} reasoning` : description;
}

export function runtimeDisplay(runtime: AgentRuntimeOverrides, key: keyof AgentRuntimeOverrides) {
  const value = runtime[key];
  if (value == null) return "—";
  if (key === "reasoning") return reasoningChoiceLabel(reasoningChoice(value));
  if (typeof value !== "number") return String(value);
  return key === "max_tokens" ? value.toLocaleString() :
    value.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 20 });
}

export function resourceDifference(assigned?: ExperimentResource[], pinned?: ExperimentResource[]) {
  if (!assigned || !pinned) return null;
  const left = new Set(assigned.map(item => item.id));
  const right = new Set(pinned.map(item => item.id));
  return [...left].filter(id => !right.has(id)).length + [...right].filter(id => !left.has(id)).length;
}

export function instructionSections(text: string) {
  const sections = new Map<string, { label: string; text: string }>();
  const occurrences = new Map<string, number>();
  let key = "introduction", label = "Introduction";
  let lines: string[] = [];
  let fence: string | undefined;
  function save() {
    const body = lines.join("\n").trim();
    if (body || key !== "introduction") sections.set(key, { label, text: body });
  }
  for (const line of text.split(/\r?\n/)) {
    const marker = /^\s*(```+|~~~+)/.exec(line)?.[1];
    if (marker && !fence) fence = marker;
    else if (marker && fence && marker[0] === fence[0] && marker.length >= fence.length && line.trim() === marker) fence = undefined;
    const heading = !fence && /^ {0,3}#{1,6}\s+(.+)$/.exec(line);
    if (!heading) {
      lines.push(line);
      continue;
    }
    save();
    label = heading[1].replace(/\s+#+\s*$/, "").trim();
    const normalized = label.toLowerCase();
    const count = (occurrences.get(normalized) ?? 0) + 1;
    occurrences.set(normalized, count);
    key = `${count}:${normalized}`;
    lines = [];
  }
  save();
  return occurrences.size ? sections : new Map<string, { label: string; text: string }>();
}
