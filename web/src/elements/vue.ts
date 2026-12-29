import { defineComponent, h, shallowRef, Teleport, type PropType, type SlotsType } from "vue";
import { registerWorkspace } from "./workspace";
import type { HostContent, WorkspaceRuntime } from "./runtime";
import { createWorkspaceRuntime as createNativeRuntime, type WorkspaceOptions as NativeOptions } from "./runtime";
import { vueRenderers, type VueRenderers } from "./chat-binding";
export { AgentFlowChat, type ChatOptions } from "./chat-binding";
export type { HostContent, WorkspaceRuntime } from "./runtime";
export type WorkspaceOptions = Omit<NativeOptions, "artifactRenderers"> & { artifactRenderers?: VueRenderers };
export function createWorkspaceRuntime(options: WorkspaceOptions = {}): WorkspaceRuntime {
  return createNativeRuntime({ ...options, artifactRenderers: vueRenderers(options.artifactRenderers) });
}

export const AgentFlowWorkspace = defineComponent({
  name: "AgentFlowWorkspace",
  props: { runtime: { type: Object as PropType<WorkspaceRuntime>, required: true } },
  slots: Object as SlotsType<{ content: HostContent }>,
  emits: ["ready", "error"],
  setup(props, { slots, emit }) {
    registerWorkspace();
    const content = shallowRef<HostContent | null>(null);
    return () => [
      h("agentflow-workspace", {
        ".runtime": props.runtime,
        "on:agentflow-ready": () => emit("ready"),
        "on:agentflow-error": () => emit("error"),
        "on:agentflow-content": (event: CustomEvent<HostContent | null>) => { content.value = event.detail; },
      }),
      content.value && slots.content
        ? h(Teleport, { to: content.value.target, key: content.value.repository?.key }, slots.content(content.value)) : null,
    ];
  },
});
