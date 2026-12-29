import { createContext, StrictMode, useContext, useMemo, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { AgentFlowWorkspace, AgentFlowChat, createWorkspaceRuntime } from "@es-agentflow/workspace/react";
import { config } from "./config";
import { repository } from "./repository";

const Label = createContext("");
const Title = () => <h1 tabIndex={-1}>{useContext(Label)}</h1>;
function Inspection() {
  return <p aria-label={useContext(Label)}>Inspection accepted</p>;
}
const renderers = { inspection: Inspection };
const options = { repository, mode: "focused" as const, conversationId: "saved" };

function Review() {
  const blocked = useRef(false);
  const [locked, setLocked] = useState(false);
  const [open, setOpen] = useState(false);
  const runtime = useMemo(() => createWorkspaceRuntime({ ...config, beforeLeave: () => !blocked.current }), []);
  return <AgentFlowWorkspace runtime={runtime}>
    {({ url, navigate, openMenu }) => <>
      <Title />
      <p>{url.pathname + url.search + url.hash}</p>
      <button onClick={event => openMenu(event.currentTarget)}>Menu</button>
      <button onClick={() => { blocked.current = !locked; setLocked(!locked); }}>{locked ? "Unlock" : "Lock"}</button>
      <button onClick={() => navigate("/records/42?view=all#top")}>Open record</button>
      <button onClick={() => navigate("/configuration/agents")}>Open settings</button>
      <button onClick={() => setOpen(!open)}>Toggle assistant</button>
      <div id="panel" hidden={!open}>
        <AgentFlowChat options={options} artifactRenderers={renderers}
          onConversationChange={id => { document.title = (id ?? "New chat") + " · " + url.pathname; }} />
      </div>
    </>}
  </AgentFlowWorkspace>;
}

createRoot(document.getElementById("root")!).render(
  <StrictMode><Label.Provider value="Host review"><Review /></Label.Provider></StrictMode>,
);
