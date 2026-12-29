import type { Component, InjectionKey } from "vue";
import type { HostContent, WorkspaceRuntime } from "./runtime";
import type { ChatArtifactRenderers, ChatRepository } from "@es-agentflow/acorn-ui-agentflow";

export const workspaceHost: InjectionKey<{
  runtime: WorkspaceRuntime;
  content: (context: HostContent | null) => void;
  ready: () => void;
  failed: () => void;
}> = Symbol("AgentFlow host");
export const rendererKey: InjectionKey<(repository: ChatRepository) => ChatArtifactRenderers> = Symbol("AgentFlow artifact renderers");
export const standaloneSetup: InjectionKey<Component> = Symbol("Standalone artifact setup");
