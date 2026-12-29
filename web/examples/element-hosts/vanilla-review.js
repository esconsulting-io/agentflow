import {
  createWorkspaceRuntime, domArtifactRenderer, registerChat, registerWorkspace,
} from "@es-agentflow/workspace/vanilla";
import { config } from "./config";
import { repository } from "./repository";

registerWorkspace();
registerChat();
const workspace = document.createElement("agentflow-workspace");
let blocked = false;
workspace.runtime = createWorkspaceRuntime({ ...config, beforeLeave: () => !blocked });
workspace.addEventListener("agentflow-content", () => {
  const content = workspace.content;
  if (!content) return;
  const { target, url } = content;
  if (!target.firstChild) {
    const heading = document.createElement("h1");
    heading.tabIndex = -1;
    heading.textContent = "Host review";
    target.append(heading, document.createElement("p"));
    function button(label, click) {
      const node = document.createElement("button");
      node.textContent = label;
      node.onclick = () => click(node);
      target.append(node);
    }
    button("Menu", node => workspace.content.openMenu(node));
    button("Lock", node => {
      blocked = !blocked;
      node.textContent = blocked ? "Unlock" : "Lock";
    });
    button("Open record", () => workspace.content.navigate("/records/42?view=all#top"));
    button("Open settings", () => workspace.content.navigate("/configuration/agents"));
    const panel = document.createElement("div");
    panel.id = "panel";
    panel.hidden = true;
    button("Toggle assistant", () => { panel.hidden = !panel.hidden; });
    const chat = document.createElement("agentflow-chat");
    chat.options = {
      repository, mode: "focused", conversationId: "saved",
      artifactRenderers: { inspection: domArtifactRenderer(node => { node.textContent = "Inspection accepted"; }) },
    };
    panel.append(chat);
    target.append(panel);
  }
  target.querySelector("p").textContent = url.pathname + url.search + url.hash;
});
document.getElementById("root").append(workspace);
