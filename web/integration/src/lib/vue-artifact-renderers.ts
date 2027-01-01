import { defineComponent, h, onErrorCaptured, ref, render, shallowRef, watch } from 'vue';
import type { AppContext, VNodeChild } from 'vue';
import { registerInlineAlert } from '@es-agentflow/acorn-ui-elements';
import { createArtifactBridge, type ChatArtifactRendererContext } from './chat-artifact-bridge.js';
export type { ChatArtifactRendererContext } from './chat-artifact-bridge.js';

export type ChatArtifactRenderers = Readonly<Record<string, (context: ChatArtifactRendererContext) => VNodeChild>>;

export function createVueArtifactRendererBridge(registry: () => ChatArtifactRenderers | undefined, appContext?: AppContext) {
  return createArtifactBridge(type => {
    const renderers = registry();
    return renderers && Object.hasOwn(renderers, type) && typeof renderers[type] === 'function' ? renderers[type] : undefined;
  }, (renderer, context) => {
    const state = shallowRef(context);
    let headerActions: HTMLElement;
    let headerStatus: HTMLElement | undefined;
    const Content = defineComponent({ setup: () => () => renderer({ ...state.value, headerActions, headerStatus }) });
    const Boundary = defineComponent({
      setup() {
        const failed = ref(false);
        onErrorCaptured(() => { failed.value = true; return false; });
        watch(state, () => { failed.value = false; });
        return () => {
          if (!failed.value) return h(Content);
          registerInlineAlert();
          return h('acorn-inline-alert', { tone: 'danger', announcement: 'assertive' },
            h('div', { 'data-acorn-inline-alert-message': '' }, 'Couldn’t display this artifact.'));
        };
      },
    });
    return {
      update(next) { state.value = next; },
      mount(body, actions, status) {
        headerStatus = status;
        headerActions = actions;
        const vnode = h(Boundary);
        vnode.appContext = appContext ?? null;
        render(vnode, body);
        return () => render(null, body);
      },
    };
  });
}
