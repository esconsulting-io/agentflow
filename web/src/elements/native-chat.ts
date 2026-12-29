import { computed, createApp, h, shallowRef } from "vue";
import LiveChatSurface from "../components/chat/LiveChatSurface.vue";
import type { ChatOptions } from "./chat";
import { screenRenderers } from "./screen-renderers";

export function mountChat(host: HTMLElement, initial: ChatOptions) {
  const options = shallowRef(initial);
  const surface = shallowRef<InstanceType<typeof LiveChatSurface>>();
  const app = createApp({
    setup() {
      const renderers = computed(() => screenRenderers(options.value.artifactRenderers));
      return () => h(LiveChatSurface, {
        ...options.value,
        ref: surface,
        artifactRenderers: renderers.value,
        onReady: () => host.dispatchEvent(new CustomEvent("agentflow-ready")),
        onConversationChange: (detail: string | null) => host.dispatchEvent(new CustomEvent("conversation-change", { detail })),
      });
    },
  });
  app.mount(host);
  return {
    live: {
      get requiresLeaveGuard() { return Boolean(surface.value?.requiresLeaveGuard); },
      get contextBlocked() { return Boolean(surface.value?.contextBlocked); },
      requestWorkspaceLeave(proceed: () => void) {
        if (surface.value) surface.value.requestWorkspaceLeave(proceed);
        else proceed();
      },
    },
    focus: () => surface.value?.focus(),
    update(next: ChatOptions) { options.value = next; },
    dispose() { app.unmount(); },
  };
}
