import { StreamProtocolError } from "./sse";
import type { RunStreamEvent } from "./generated/types.gen";

export type StructuredOutput =
  | {
      status: "preview";
      fragment: string;
      generation: number;
      fields: Readonly<Record<string, unknown>>;
    }
  | { status: "blocked"; message: string }
  | { status: "validated"; value: Record<string, unknown> };

/** One instance per structured root turn. Only complete top-level fields are exposed
 * as draft values. The canonical delta can differ after repair or citation expansion. */
export class StructuredOutputReader {
  private generation?: number;
  private depth = 0;
  private quoted = false;
  private escaped = false;
  private field = "";
  private fields: Record<string, unknown> = {};

  read(event: RunStreamEvent): StructuredOutput | undefined {
    if (
      event.type !== "delta" ||
      event.parent_call_id ||
      (event.root_call_id && event.root_call_id !== event.call_id) ||
      event.metadata?.content_type === "reasoning"
    )
      return;
    const content = event.content;
    if (typeof content === "string") {
      if (
        event.metadata?.terminal_outcome === "blocked" ||
        event.metadata?.guardrail_block === true
      )
        return { status: "blocked", message: content };
      if (event.metadata?.structured_result !== true) return;
      const value = JSON.parse(content);
      if (!value || typeof value !== "object" || Array.isArray(value))
        throw new StreamProtocolError("Expected a structured response object");
      return { status: "validated", value };
    }
    if (
      !content ||
      typeof content !== "object" ||
      !("type" in content) ||
      content.type !== "structured_preview"
    )
      return;
    const { generation, fragment } = content as Record<string, unknown>;
    if (
      typeof generation !== "number" ||
      !Number.isSafeInteger(generation) ||
      typeof fragment !== "string"
    )
      throw new StreamProtocolError("Invalid structured preview");
    if (this.generation !== generation) {
      this.generation = generation;
      this.depth = 0;
      this.quoted = this.escaped = false;
      this.field = "";
      this.fields = {};
    }
    const previous = this.fields;
    for (const char of fragment) {
      if (!this.quoted && this.depth === 1 && (char === "," || char === "}")) {
        // An invalid draft may still be repaired by Core. Never promote it to a result.
        try {
          const parsed = JSON.parse("{" + this.field + "}");
          if (this.fields === previous) this.fields = { ...previous };
          Object.defineProperties(this.fields, Object.getOwnPropertyDescriptors(parsed));
        } catch {
          this.fields = {};
        }
        this.field = "";
      } else if (this.depth) this.field += char;
      if (this.escaped) this.escaped = false;
      else if (this.quoted && char === "\\") this.escaped = true;
      else if (char === '"') this.quoted = !this.quoted;
      else if (!this.quoted && (char === "{" || char === "[")) this.depth++;
      else if (!this.quoted && (char === "}" || char === "]")) this.depth--;
    }
    return { status: "preview", generation, fragment, fields: this.fields };
  }
}
