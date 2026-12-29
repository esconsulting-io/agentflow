import {
  createElement, Fragment, useImperativeHandle, useLayoutEffect, useMemo, useRef, useState,
  type ComponentType, type ReactPortal, type Ref,
} from "react";
import { createPortal } from "react-dom";
import type { ChatArtifactRendererContext } from "@es-agentflow/acorn-ui-agentflow/conversation";
import { domArtifactRenderer, registerChat, type AgentFlowChatElement, type ChatOptions } from "./chat";
export type { AgentFlowChatElement, ChatOptions } from "./chat";

export type ArtifactRenderers = Readonly<Record<string, ComponentType<ChatArtifactRendererContext>>>;

export function useArtifactPortals(components?: ArtifactRenderers) {
  const [portals, setPortals] = useState(new Map<HTMLElement, ReactPortal>());
  const renderers = useMemo(() => components && Object.fromEntries(
    Object.entries(components).map(([type, Component]) => [type, domArtifactRenderer((target, context) => {
      const portal = createPortal(createElement(Component, context), target, context.conversationId + "/" + context.artifact.id);
      setPortals(previous => new Map(previous).set(target, portal));
      return () => setPortals(previous => {
        const next = new Map(previous);
        next.delete(target);
        return next;
      });
    })]),
  ), [components]);
  return { renderers, portals: [...portals.values()] };
}

export interface AgentFlowChatProps {
  ref?: Ref<AgentFlowChatElement>;
  options: ChatOptions;
  artifactRenderers?: ArtifactRenderers;
  onReady?: () => void;
  onConversationChange?: (id: string | null) => void;
}

export function AgentFlowChat({ ref, options, artifactRenderers, onReady, onConversationChange }: AgentFlowChatProps) {
  const element = useRef<AgentFlowChatElement>(null);
  const { renderers, portals } = useArtifactPortals(artifactRenderers);
  useLayoutEffect(() => {
    registerChat();
    const chat = element.current!;
    const ready = () => onReady?.();
    const changed = (event: Event) => onConversationChange?.((event as CustomEvent<string | null>).detail);
    chat.addEventListener("agentflow-ready", ready);
    chat.addEventListener("conversation-change", changed);
    return () => {
      chat.removeEventListener("agentflow-ready", ready);
      chat.removeEventListener("conversation-change", changed);
    };
  }, [onReady, onConversationChange]);
  useLayoutEffect(() => {
    element.current!.options = renderers ? { ...options, artifactRenderers: renderers } : options;
  }, [options, renderers]);
  useImperativeHandle(ref, () => element.current!, []);
  return createElement(Fragment, null, createElement("agentflow-chat", { ref: element }), portals);
}
