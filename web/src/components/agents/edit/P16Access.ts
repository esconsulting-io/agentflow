// P16 · Permission, scope and feature variants: what other scenes' components read. Owner: the P16 scene session.
import { computed } from "vue";
import { accessOf, hiddenSections } from "../../../lib/agents/access";
import { useAgentScene } from "../scene-context";

/** True while the open agent's section is one this workspace has turned off (Knowledge Bases). */
export function useSectionHidden() {
  const scene = useAgentScene();
  return computed(() => scene.workspace.route.value.kind === "detail" && hiddenSections(accessOf(scene.repository.value)).includes(scene.workspace.route.value.section));
}
