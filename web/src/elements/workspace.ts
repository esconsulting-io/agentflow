import { register } from "./register";
import { mountWorkspace } from "./native-workspace";
import type { HostContent, WorkspaceRuntime } from "./runtime";
import "./workspace.css";

export class AgentFlowWorkspaceElement extends HTMLElement {
  #runtime?: WorkspaceRuntime;
  #dispose?: () => void;
  #content: HostContent | null = null;
  get content() { return this.#content; }
  get runtime() { return this.#runtime; }
  set runtime(value: WorkspaceRuntime | undefined) {
    if (this.#runtime === value) return;
    this.#unmount();
    this.#runtime = value;
    this.#mount();
  }
  connectedCallback() {
    this.dataset.acornModelPickerPresentation ??= "menu";
    this.dataset.acornFilterChipPresentation ??= "dropdown";
    if (Object.hasOwn(this, "runtime")) {
      const runtime = this.runtime;
      Reflect.deleteProperty(this, "runtime");
      this.runtime = runtime;
    }
    this.#mount();
  }
  disconnectedCallback() { this.#unmount(); }
  #mount() {
    const runtime = this.runtime;
    if (!runtime || !this.isConnected || this.#dispose) return;
    this.#dispose = mountWorkspace(this, {
      runtime,
      ready: () => this.dispatchEvent(new CustomEvent("agentflow-ready")),
      failed: () => this.dispatchEvent(new CustomEvent("agentflow-error")),
      content: content => {
        this.#content = content;
        runtime.onContent?.(content);
        this.dispatchEvent(new CustomEvent("agentflow-content", { detail: content }));
      },
    });
  }
  #unmount() {
    this.#dispose?.();
    this.#dispose = undefined;
  }
}

export function registerWorkspace() { register("agentflow-workspace", AgentFlowWorkspaceElement); }
declare global {
  interface HTMLElementTagNameMap { "agentflow-workspace": AgentFlowWorkspaceElement }
}
