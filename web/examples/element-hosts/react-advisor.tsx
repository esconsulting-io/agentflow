import { StrictMode, useRef } from "react";
import { createRoot } from "react-dom/client";
import { AgentFlowChat, type AgentFlowChatElement } from "@es-agentflow/workspace/react/chat";
import { repository } from "./repository";

function Advisor() {
  const chat = useRef<AgentFlowChatElement>(null);
  return <AgentFlowChat ref={chat} options={{ repository, mode: "conversation", conversationId: "saved" }}
    onReady={() => {
      chat.current?.focus();
      document.title = "Advisor ready";
    }} />;
}
createRoot(document.getElementById("root")!).render(<StrictMode><Advisor /></StrictMode>);
