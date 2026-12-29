import { createApp, h, inject, ref } from "vue";
import { AgentFlowWorkspace, AgentFlowChat, createWorkspaceRuntime, type HostContent } from "@es-agentflow/workspace/vue";
import { config } from "./config";
import { repository } from "./repository";

const blocked = ref(false);
const runtime = createWorkspaceRuntime({
  ...config,
  beforeLeave: () => !blocked.value,
});
const Title = { setup() {
  const label = inject("label");
  return () => h("h1", { tabindex: -1 }, String(label));
} };
const open = ref(false);
const chat = { repository, mode: "focused" as const, conversationId: "saved",
  artifactRenderers: { inspection: () => h("p", "Inspection accepted") } };
const app = createApp(() => h(AgentFlowWorkspace, { runtime }, {
  content({ url, navigate, openMenu }: HostContent) {
    return [
      h(Title), h("p", url.pathname + url.search + url.hash),
      h("button", { onClick: (event: MouseEvent) => openMenu(event.currentTarget as HTMLButtonElement) }, "Menu"),
      h("button", { onClick: () => { blocked.value = !blocked.value; } }, blocked.value ? "Unlock" : "Lock"),
      h("button", { onClick: () => navigate("/records/42?view=all#top") }, "Open record"),
      h("button", { onClick: () => navigate("/configuration/agents") }, "Open settings"),
      h("button", { onClick: () => { open.value = !open.value; } }, "Toggle assistant"),
      h("div", { id: "panel", hidden: !open.value }, [h(AgentFlowChat, { options: chat })]),
    ];
  },
}));
app.provide("label", "Host review");
app.mount("#root");
