import assert from "node:assert/strict";
import test from "node:test";
import { computed, shallowRef } from "vue";
import type { ModelInfo } from "../src/lib/responses/models.ts";
import { useModelRead } from "../src/components/agents/create/P02Models.ts";
import type { ModelRead } from "../src/components/agents/create/P02Models.ts";
import type { AgentSceneContext } from "../src/components/agents/scene-context.ts";
import { ConfigFieldError, modelMessages, prepareModelUpdate, resolveDefaultModel } from "../src/lib/agents/config.ts";

// P02 · model save preparation (catalog W06). Pure rules; the browser spec covers them through the app.
const model = (id: string, options: { efforts?: string[] | null; sampling?: string[]; available?: boolean; accessible?: boolean | null; topP?: boolean } = {}) => ({ id, name: id, available: options.available ?? true, provider_accessible: options.accessible ?? true, supported_reasoning_efforts: options.efforts ?? null, capabilities: { supported_sampling_parameters: options.sampling ?? [], supports_top_p: options.topP ?? true } }) as unknown as ModelInfo;
const models = [model("off", { available: false }), model("locked", { accessible: false }), model("first"), model("second")];

test("Default resolves to the first model that can run", () => {
  assert.equal(resolveDefaultModel(models), "first");
  assert.equal(resolveDefaultModel([model("off", { available: false })]), null);
});
test("a model update is checked and completed before it is sent", () => {
  const catalogue = [model("wide", { efforts: ["low", "high"], sampling: ["temperature", "top_p"] }), model("narrow", { efforts: ["low"], sampling: ["top_p"], topP: false }), model("locked", { accessible: false })];
  const refused = (run: () => unknown, field: string, message: string) => assert.throws(run, (error: unknown) => error instanceof ConfigFieldError && error.field === field && error.message === message);
  // Default becomes a concrete ID, even when only the effort changed and no model was saved.
  assert.deepEqual(prepareModelUpdate({ model: "" }, { model: "narrow" }, catalogue), { model: "wide" });
  assert.deepEqual(prepareModelUpdate({ reasoning: { mode: "effort", effort: "low" } }, {}, catalogue), { reasoning: { mode: "effort", effort: "low" }, model: "wide" });
  // The chosen model is never replaced: one that cannot run is refused.
  refused(() => prepareModelUpdate({ model: "locked" }, {}, catalogue), "model", modelMessages.unavailable);
  refused(() => prepareModelUpdate({ reasoning: { mode: "effort", effort: "low" } }, { model: "retired" }, catalogue), "model", modelMessages.unavailable);
  refused(() => prepareModelUpdate({ model: "wide" }, {}, [model("locked", { accessible: false })]), "model", modelMessages.noModel);
  // The effort is checked against the model being saved, whichever of the two changed.
  refused(() => prepareModelUpdate({ model: "narrow" }, { model: "wide", reasoning: { mode: "effort", effort: "high" } }, catalogue), "reasoning", modelMessages.unsupportedEffort);
  refused(() => prepareModelUpdate({ reasoning: { mode: "effort", effort: "high" } }, { model: "narrow" }, catalogue), "reasoning", modelMessages.unsupportedEffort);
  assert.deepEqual(prepareModelUpdate({ reasoning: null }, { model: "narrow", reasoning: { mode: "effort", effort: "low" } }, catalogue), { reasoning: null });
  // Saved sampling the model does not support is reset with null; supported or unsaved values are left alone.
  assert.deepEqual(prepareModelUpdate({ model: "narrow", reasoning: { mode: "effort", effort: "low" } }, { model: "wide", reasoning: { mode: "effort", effort: "high" }, temperature: 0.3, top_p: 0.9 }, catalogue), { model: "narrow", reasoning: { mode: "effort", effort: "low" }, temperature: null, top_p: null });
  assert.deepEqual(prepareModelUpdate({ model: "wide" }, { model: "narrow", temperature: 0.3, top_p: 0.9 }, catalogue), { model: "wide" });
});

test("a late model catalog from the previous scope cannot replace the active options", async () => {
  const previous = Promise.withResolvers<ModelInfo[]>();
  const current = Promise.withResolvers<ModelInfo[]>();
  const previousScope = { catalog: previous.promise, read: { status: "idle", items: [] } as ModelRead };
  const currentScope = { catalog: current.promise, read: { status: "idle", items: [] } as ModelRead };
  const active = shallowRef(previousScope);
  const scene = {
    state: () => computed(() => active.value.read),
    repository: computed(() => ({ configModels: () => active.value.catalog })),
  } as unknown as AgentSceneContext;
  const { store, load } = useModelRead(scene);

  const pending = load();
  active.value = currentScope;
  const fresh = load();
  current.resolve([model("available-here")]);
  await fresh;
  previous.resolve([model("available-in-previous-scope")]);
  await pending;

  assert.equal(store.value.status, "ready");
  assert.deepEqual(store.value.items.map(item => item.id), ["available-here"]);
});
