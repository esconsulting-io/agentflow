import { h } from "vue";
import type { ChatArtifactRenderers } from "@es-agentflow/acorn-ui-agentflow";
import type { ArtifactRenderers } from "./runtime";

export function screenRenderers(registry?: ArtifactRenderers): ChatArtifactRenderers | undefined {
  if (!registry) return;
  const renderers: Record<string, ChatArtifactRenderers[string]> = Object.create(null);
  const cleanups = new WeakMap<HTMLElement, () => void>();
  function release(target: HTMLElement) {
    cleanups.get(target)?.();
    cleanups.delete(target);
  }
  for (const [type, render] of Object.entries(registry)) {
    renderers[type] = context => {
      const mount = (node: { el: unknown }) => {
        const target = node.el as HTMLElement;
        release(target);
        const cleanup = render(target, context);
        if (cleanup) cleanups.set(target, cleanup);
      };
      return h("div", {
        key: context.artifact.id,
        onVnodeMounted: mount,
        onVnodeUpdated: mount,
        onVnodeBeforeUnmount(node) { release(node.el as HTMLElement); },
      });
    };
  }
  return renderers;
}
