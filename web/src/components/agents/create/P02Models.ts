// P02 · The runtime models the saved-detail Model picker offers, read once per workspace scope.
// Shared by AgentConfigSection.vue and create/P02ModelFields.vue through `scene.state("p02.models")`.
import { reactive } from "vue";
import type { ModelInfo } from "../../../lib/responses/models.ts";
import type { AgentSceneContext } from "../scene-context";

export interface ModelRead { status: "idle" | "loading" | "ready" | "error"; items: ModelInfo[] }
export function useModelRead(scene: AgentSceneContext) {
  const store = scene.state("p02.models", () => reactive<ModelRead>({ status: "idle", items: [] }));
  // One read at a time: it starts when the picker first mounts, and Retry is offered only after a
  // failure. A read still in flight when the workspace scope changes fills the state it started
  // with, which that scope's pickers no longer use.
  async function load() {
    const read = store.value;
    if (read.status === "loading") return;
    read.status = "loading";
    try { read.items = await scene.repository.value.configModels(new AbortController().signal);read.status = "ready"; }
    // A failed read is shown as failed. It is never an empty catalogue, and the chosen model stays.
    catch { read.status = "error"; }
  }
  return { store, load };
}
