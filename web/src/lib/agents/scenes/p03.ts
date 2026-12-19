// P03 · Response format. Owner: the P03 scene session (docs/workflows/scenes/README.md).
// This scene's contributions to shared operations: see ./registry.ts for what can be declared.
//
// P03 owns one draft slice, `config.responseFormat` (the format, or null for none), and one key of
// the agent's configuration, `llm_config.response_format`:
//   hydrate        the saved format after every detail read and every confirmed Config save
//   save           the format joins the single Config PATCH when it changed; null removes it
//   createPayload  the format joins the single create request when one was chosen
// The section and its editor are components (create/P03ResponseFormat.vue), mounted after the
// Config form: the on/off control, its summary and the entry to the editor belong together, and
// the Config form has no field kind for an action, so P03 adds no `configForm` field.
import type { ResponseFormat } from "../../responses/models.ts";
import { deepEqual } from "../draft.ts";
import { parseResponseFormat, responseFormatSlice, sameResponseFormat } from "../response-format.ts";
import { defineAgentScene } from "./registry.ts";

const saved = (config: { llm_config?: unknown }) => parseResponseFormat((config.llm_config as { response_format?: unknown } | null | undefined)?.response_format);

export default defineAgentScene({
  id: "P03",
  sliceLabels: { [responseFormatSlice]: "Response format" },
  hydrate: config => ({ [responseFormatSlice]: saved(config) }),
  // Preview data has no response format: the control starts off and its changes are kept for the session.
  previewSlices: () => ({ [responseFormatSlice]: null }),
  save: [{
    domain: "config", kind: "fields", slices: [responseFormatSlice],
    fields({ drafts, baselines }) {
      const draft = drafts[responseFormatSlice] ?? null;
      // An unchanged format is not sent. Null is explicit: Core removes the key (llm_config merges per key).
      return deepEqual(draft, baselines[responseFormatSlice] ?? null) ? {} : { llm_config: { response_format: draft } };
    },
    // The whole format must be what was sent. The default rule compares only sent keys, so it
    // would accept a saved schema that still has a property this save removed.
    equivalent: (field, sent, read) => field === "llm_config.response_format" ? sameResponseFormat(sent, read) : undefined,
  }],
  createPayload(values) {
    const format: ResponseFormat | null = values[responseFormatSlice] ?? null;
    // No format is the default, so nothing is sent for it; P01 supplies llm_config.model.
    return format ? { llm_config: { response_format: format } } : {};
  },
});
