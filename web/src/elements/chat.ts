import type { ChatRepository, ChatQuestionSetContext } from "@es-agentflow/acorn-ui-agentflow/conversation";
import type { AgentLabSeedRequest } from "@es-agentflow/sdk";
import type { SplitLayoutElement } from "@es-agentflow/acorn-ui-elements";
import type { ArtifactRenderer, ArtifactRenderers } from "./runtime";
import { register } from "./register";
import { mountChat } from "./native-chat";
import "./workspace.css";

export function domArtifactRenderer(render: ArtifactRenderer) { return render; }

export interface ChatOptions {
  repository: ChatRepository;
  mode?: "workspace" | "conversation" | "focused" | "inbox";
  conversationId?: string;
  artifactSplit?: SplitLayoutElement;
  artifactRenderers?: ArtifactRenderers;
  showConversationInfo?: boolean;
  wikiHref?: (path: string) => string;
  openAgentLab?: (seed: AgentLabSeedRequest) => void;
  questionSets?: ChatQuestionSetContext;
}

export class AgentFlowChatElement extends HTMLElement {
  #options?: ChatOptions;
  #surface?: ReturnType<typeof mountChat>;
  get options() { return this.#options; }
  set options(value: ChatOptions | undefined) {
    const old = this.#options;
    if (old === value) return;
    if (old?.repository !== value?.repository || old?.mode !== value?.mode || old?.artifactSplit !== value?.artifactSplit) {
      this.#unmount();
    }
    this.#options = value;
    if (this.#surface && value) this.#surface.update(value);
    else this.#mount();
  }
  get requiresLeaveGuard() { return this.#surface?.live.requiresLeaveGuard ?? false; }
  get contextBlocked() { return this.#surface?.live.contextBlocked ?? false; }
  focus() { this.#surface?.focus(); }
  requestWorkspaceLeave(proceed: () => void) {
    if (this.#surface) this.#surface.live.requestWorkspaceLeave(proceed);
    else proceed();
  }
  connectedCallback() {
    this.dataset.acornModelPickerPresentation ??= "menu";
    if (Object.hasOwn(this, "options")) {
      const options = this.options;
      Reflect.deleteProperty(this, "options");
      this.options = options;
    }
    this.#mount();
  }
  disconnectedCallback() { this.#unmount(); }
  #mount() {
    if (!this.#surface && this.isConnected && this.options) this.#surface = mountChat(this, this.options);
  }
  #unmount() {
    this.#surface?.dispose();
    this.#surface = undefined;
  }
}

export function registerChat() { register("agentflow-chat", AgentFlowChatElement); }
declare global {
  interface HTMLElementTagNameMap { "agentflow-chat": AgentFlowChatElement }
}
