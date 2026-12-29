import {
  createElement, Fragment, useImperativeHandle, useLayoutEffect, useMemo, useRef, useState, type ReactNode, type Ref,
} from "react";
import { createPortal } from "react-dom";
import { registerWorkspace, type AgentFlowWorkspaceElement } from "./workspace";
import { useArtifactPortals, type ArtifactRenderers } from "./react-chat";
import type { HostContent, WorkspaceRuntime } from "./runtime";
export { AgentFlowChat, type AgentFlowChatProps, type AgentFlowChatElement, type ArtifactRenderers, type ChatOptions } from "./react-chat";
export { createWorkspaceRuntime, type HostContent, type WorkspaceOptions, type WorkspaceRuntime } from "./runtime";
export type { AgentFlowWorkspaceElement } from "./workspace";

export interface AgentFlowWorkspaceProps {
  ref?: Ref<AgentFlowWorkspaceElement>;
  runtime: WorkspaceRuntime;
  artifactRenderers?: ArtifactRenderers;
  children?: (content: HostContent) => ReactNode;
  onReady?: () => void;
  onError?: () => void;
}

export function AgentFlowWorkspace({ ref, runtime, artifactRenderers, children, onReady, onError }: AgentFlowWorkspaceProps) {
  const element = useRef<AgentFlowWorkspaceElement>(null);
  const [content, setContent] = useState<HostContent | null>(null);
  const { renderers, portals } = useArtifactPortals(artifactRenderers);
  const configured = useMemo(() => renderers ? { ...runtime, artifactRenderers: renderers } : runtime, [runtime, renderers]);
  useLayoutEffect(() => {
    registerWorkspace();
    const workspace = element.current!;
    const ready = () => onReady?.();
    const failed = () => onError?.();
    const changed = () => setContent(workspace.content);
    workspace.addEventListener("agentflow-ready", ready);
    workspace.addEventListener("agentflow-error", failed);
    workspace.addEventListener("agentflow-content", changed);
    return () => {
      workspace.removeEventListener("agentflow-ready", ready);
      workspace.removeEventListener("agentflow-error", failed);
      workspace.removeEventListener("agentflow-content", changed);
    };
  }, [onReady, onError]);
  useLayoutEffect(() => {
    element.current!.runtime = configured;
  }, [configured]);
  useImperativeHandle(ref, () => element.current!, []);
  return createElement(Fragment, null,
    createElement("agentflow-workspace", { ref: element }),
    content && children ? createPortal(children(content), content.target, content.repository?.key) : null,
    portals,
  );
}
