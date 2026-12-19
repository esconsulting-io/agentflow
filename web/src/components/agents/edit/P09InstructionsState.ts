// P09 · Instructions: the view state shared by every mount of the scene, and by the scenes that
// build on it (P10 Prompt Builder, P11 prompt block). Owner: the P09 scene session.
//
//   const view = instructionsViewState(useAgentScene());   // a ref; read `.value` each time
//   view.value.view === "blocks"                            // Block Preview is showing
//   view.value.snapshot?.blocks                             // the saved included blocks, in order
//
// The state is per workspace scope and is reset when another agent opens. P09 keeps `snapshot` in
// step with the repository after every detail read and every save attempt.
import { reactive } from "vue";
import type { InstructionsSnapshot, InvocationMode } from "../../../lib/agents/instructions";
import type { AgentSceneContext } from "../scene-context";

export type InstructionsView = "full" | "blocks";
export interface PublishedPreview { status: "idle" | "loading" | "ready" | "error"; text: string; reason: string }
/** The ID of the empty element inside Block Preview, after Custom instructions, where P10 can teleport its inline builder. */
export const instructionsBuilderSlotId = "p09-builder-slot";
export const idlePreview = (): PublishedPreview => ({ status: "idle", text: "", reason: "" });
export function instructionsViewState(scene: Pick<AgentSceneContext, "state">) {
  return scene.state("p09.instructions", () => reactive({
    /** The agent this state is about; "" when none is open. */
    agentId: "",
    /** Full Preview or Block Preview. Entering Edit selects "blocks". */
    view: "full" as InstructionsView,
    /** The invocation mode Full Preview shows. */
    mode: "direct" as InvocationMode,
    /** The saved instructions and included blocks, as the repository last read them. */
    snapshot: null as InstructionsSnapshot | null,
    /** The published prompt for `mode`. One request at a time: a newer one retires the older. */
    preview: idlePreview(),
    /** The request `preview` is waiting for. Held raw (markRaw): only its identity matters. */
    request: null as { controller: AbortController } | null,
    /** IDs of the Block Preview blocks that are expanded. */
    open: [] as string[],
    /** Counts Saves refused for the conflict, so its message is announced again each time. */
    refusals: 0,
    /** True while P10's inline Prompt Builder is showing in the builder slot; Block Preview then leaves out its read-only "Other prompt blocks" list. Set only by P10. */
    /** Reload instructions: idle, reading, or the last read failed. */
    reload: "idle" as "idle" | "loading" | "error",
  }));
}
