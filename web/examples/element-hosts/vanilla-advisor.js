import { registerChat } from "@es-agentflow/workspace/vanilla/chat";
import { repository } from "./repository";

const chat = document.createElement("agentflow-chat");
chat.options = { repository, mode: "conversation", conversationId: "saved" };
chat.addEventListener("agentflow-ready", () => { document.title = "Advisor ready"; });
document.getElementById("root").append(chat);
registerChat();
registerChat();
