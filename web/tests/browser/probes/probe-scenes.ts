// TEST ONLY. The local browser-test server (tests/browser/vite.config.ts) serves this module in
// place of src/lib/agents/scenes/test-only.ts, so the foundation's seams can be exercised before
// any scene claims them. It registers nothing unless a test sets the flag with addInitScript, so
// every other browser test sees the production registry.
//
// The flag is `true`, or a comma-separated list of options:
//   no-preview    no preview-mode slices, to test a field whose slice never loads
//   half-loaded   the save contribution also names a slice that is never loaded
//   late-slice    as half-loaded, but that slice loads from the third read of the saved config on
//   unlabelled    no sliceLabels, to test messages that cannot name what was not saved
//   bad-preview   previewSlices throws
//   uncloneable   hydrate returns a value the session cannot copy
//   guard         SceneProbe.vue registers a leave guard with `advice` and a counted `discard()`
import { defineAgentScene } from "../../../src/lib/agents/scenes/registry.ts";
import type { AgentSceneDefinition } from "../../../src/lib/agents/scenes/registry.ts";

const flag = (globalThis as { __agentSceneProbe?: boolean | string }).__agentSceneProbe;
export const probeEnabled = flag === true || typeof flag === "string";
const options = new Set(typeof flag === "string" ? flag.split(",") : []);
type Probe = { on: boolean };
const slice = "config.probe", second = "config.probe-second", text = "config.probe-text";
const needsSecond = options.has("half-loaded") || options.has("late-slice");
let reads = 0;
const probe = defineAgentScene({
  id: "PROBE",
  ...(options.has("unlabelled") ? {} : { sliceLabels: { [slice]: "Probe turns", [text]: "Probe animation" } }),
  claims: ["list-header-actions"],
  hydrate: config => ({ [slice]: { on: config.max_turns === 20, ...(options.has("uncloneable") ? { oops: () => {} } : {}) }, ...(options.has("late-slice") && ++reads >= 3 ? { [second]: { loaded: true } } : {}), ...(options.has("text") ? { [text]: { text: config.animation_type ?? "" } } : {}) }) as never,
  ...(options.has("no-preview") ? {} : { previewSlices: () => { if (options.has("bad-preview")) throw new Error("probe preview failure");return { [slice]: { on: false } } as never; } }),
  save: [{ domain: "config", kind: "fields", slices: needsSecond ? [slice, second] : [slice], fields: ({ drafts, baselines }) => {
    const draft = (drafts as Record<string, Probe>)[slice], base = (baselines as Record<string, Probe>)[slice];
    return draft.on === base.on ? {} : { max_turns: draft.on ? 20 : 10 };
  } }, ...(options.has("text") ? [{ domain: "config", kind: "fields" as const, slices: [text], fields: ({ drafts, baselines }: { drafts: unknown; baselines: unknown }) => {
    const draft = (drafts as Record<string, { text: string }>)[text], base = (baselines as Record<string, { text: string }>)[text];
    return draft.text === base.text ? {} : { animation_type: draft.text };
  } }] : [])],
  configForm: context => context !== "edit" ? null : {
    slices: options.has("text") ? [slice, text] : [slice],
    groups: [{ key: "probe.group", label: "Probe settings", description: "A test-only group contributed through the scene registry." }],
    fields: [{ key: "probe.on", group: "probe.group", kind: "boolean", label: "Probe turns" }, ...(options.has("text") ? [{ key: "probe.text", group: "probe.group", kind: "text", label: "Probe animation" }] : [])],
    values: drafts => ({ "probe.on": (drafts[slice] as Probe | undefined)?.on ?? false, ...(options.has("text") ? { "probe.text": (drafts[text] as { text: string } | undefined)?.text ?? "" } : {}) }),
    change: (values, drafts) => ({
      ...(values["probe.on"] === (drafts[slice] as Probe | undefined)?.on ? {} : { [slice]: { on: values["probe.on"] === true } }),
      ...(options.has("text") && values["probe.text"] !== (drafts[text] as { text: string } | undefined)?.text ? { [text]: { text: String(values["probe.text"] ?? "") } } : {}),
    }),
  },
});
export const testOnlyScenes: readonly AgentSceneDefinition[] = probeEnabled ? [probe] : [];
