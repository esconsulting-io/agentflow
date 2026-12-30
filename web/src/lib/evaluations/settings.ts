import { reasoningChoice, reasoningChoiceLabel } from "../agents/reasoning.ts";
import { instructionsBlockId } from "../agents/sdk-context.ts";
import { advancedRows } from "../experiment-settings.ts";
import { formatModelName } from "../model-display.ts";
import type { Attempt } from "./contracts.ts";

interface ResourceChange {
  add?: string[];
  remove?: string[];
  assign?: { id: string }[];
  unsaved?: { name: string; body: string }[];
}

export function evaluationSettings(attempt: Pick<Attempt, "model_id" | "reasoning" | "overrides">) {
  const rows: Record<string, string> = {
    Model: attempt.model_id ? formatModelName(attempt.model_id) : "Unavailable",
    "Reasoning effort": reasoningChoiceLabel(attempt.reasoning.mode === "default" ? "" : reasoningChoice(attempt.reasoning)),
  };
  const overrides = attempt.overrides;
  if (!overrides) return rows;
  for (const [key, value] of Object.entries(overrides.runtime_overrides ?? {})) {
    const label = advancedRows.find(field => field.wire === key)?.label ?? key.replaceAll("_", " ");
    rows[label] = value === null ? "Default" : typeof value === "object" ? JSON.stringify(value) : String(value);
  }
  for (const [key, label] of Object.entries({
    prompt_blocks: "Prompts", skills: "Skills", tools: "Tools", artifact_types: "Artifacts",
    knowledge_bases: "Knowledge bases", guardrails: "Guardrails", selected_tools: "Tools", artifacts: "Artifacts",
  })) {
    const change = overrides[key] as ResourceChange | string[] | { name: string; body: string }[] | null;
    if (!change) continue;
    if (Array.isArray(change)) {
      rows[label] = change.map(item => typeof item === "string" ? item : item.name + "\n" + item.body).join("\n") || "None";
      continue;
    }
    const lines = [
      ...(change.add ?? []).map(name => "Add " + name),
      ...(change.remove ?? []).map(name => "Remove " + name),
      ...(change.assign ?? []).map(item => "Assign " + item.id),
    ];
    for (const item of change.unsaved ?? []) {
      if (key === "prompt_blocks" && item.name === instructionsBlockId) rows.Instructions = item.body;
      else lines.push(item.name + "\n" + item.body);
    }
    if (lines.length) rows[label] = lines.join("\n");
  }
  return rows;
}
