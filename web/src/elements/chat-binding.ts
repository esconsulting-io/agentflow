import { computed, defineComponent, Fragment, getCurrentInstance, h, render, shallowRef, type PropType, type VNodeChild } from "vue";
import type { ChatArtifactRenderers } from "@es-agentflow/acorn-ui-agentflow/conversation";
import { registerChat, type AgentFlowChatElement, type ChatOptions as NativeChatOptions } from "./chat";
import type { ArtifactRenderers } from "./runtime";

export type VueRenderers = ChatArtifactRenderers<VNodeChild>;
export type ChatOptions = Omit<NativeChatOptions, "artifactRenderers"> & { artifactRenderers?: VueRenderers };
export function vueRenderers(renderers?: VueRenderers): ArtifactRenderers | undefined {
  const context = getCurrentInstance()?.appContext;
  return renderers && Object.fromEntries(Object.entries(renderers).map(([type, component]) => [
    type, (target, props) => {
      const node = h(Fragment, [component(props)]);
      if (context) node.appContext = context;
      render(node, target);
      return () => render(null, target);
    },
  ] as const));
}

export const AgentFlowChat = defineComponent({
  name: "AgentFlowChat",
  props: { options: { type: Object as PropType<ChatOptions>, required: true } },
  emits: { ready: () => true, "conversation-change": (_id: string | null) => true },
  setup(props, { expose, emit }) {
    registerChat();
    const element = shallowRef<AgentFlowChatElement>();
    const options = computed(() => ({ ...props.options, artifactRenderers: vueRenderers(props.options.artifactRenderers) }));
    expose({
      focus: () => element.value?.focus(),
      get requiresLeaveGuard() { return element.value?.requiresLeaveGuard ?? false; },
      get contextBlocked() { return element.value?.contextBlocked ?? false; },
      requestWorkspaceLeave(proceed: () => void) {
        if (element.value) element.value.requestWorkspaceLeave(proceed);
        else proceed();
      },
    });
    return () => h("agentflow-chat", {
      ref: element,
      ".options": options.value,
      "on:agentflow-ready": () => emit("ready"),
      "on:conversation-change": (event: CustomEvent<string | null>) => emit("conversation-change", event.detail),
    });
  },
});
