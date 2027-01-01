import {parseReasoningConfig} from "../chat-wire/conversation-data.js";
import type { ReasoningConfig } from "../chat-wire/conversation-data.js";

export const reasoningEfforts = ["none", "minimal", "low", "medium", "high", "xhigh", "max"] as const;
export function effortLabel(value: string) {
  const effort = value.toLowerCase();
  if (effort === "xhigh" || effort === "extra high") return "Extra High";
  return value.charAt(0).toUpperCase() + value.slice(1);
}

export function reasoningChoice(value?: unknown): string {
  const reasoning = value == null ? null : parseReasoningConfig(value);
  switch (reasoning?.mode) {
    case "disabled": return "none";
    case "enabled": return "enabled";
    case "effort": return reasoning.effort ?? "";
    case "budget": return `budget:${reasoning.reasoning_budget_tokens}`;
    default: return "";
  }
}

export function reasoningChoiceLabel(choice: string): string {
  if (choice === "") return "Default";
  if (choice.startsWith("budget:")) return `Budget (${Number(choice.slice("budget:".length)).toLocaleString("en-US")} tokens)`;
  return effortLabel(choice);
}

export function reasoningFromChoice(value: string): ReasoningConfig | null {
  if (!value) return null;
  if (value === "none") return { mode: "disabled" };
  if (value === "enabled") return { mode: "enabled" };
  if (value.startsWith("budget:")) return { mode: "budget", reasoning_budget_tokens: Number(value.slice("budget:".length)) };
  const effort = reasoningEfforts.find(choice => choice === value);
  if (!effort) throw new Error("Unknown reasoning effort.");
  return { mode: "effort", effort };
}
