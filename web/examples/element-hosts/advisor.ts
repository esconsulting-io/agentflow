import { createApp, h } from "vue";
import { AgentFlowChat } from "@es-agentflow/workspace/vue/chat";
import { repository } from "./repository";

createApp(() => h(AgentFlowChat, {
  options: { repository, mode: "conversation", conversationId: "saved" },
  onReady: () => { document.title = "Advisor ready"; },
})).mount("#root");
