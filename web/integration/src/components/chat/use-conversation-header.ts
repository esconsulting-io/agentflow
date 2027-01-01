import { shallowRef, watchEffect } from 'vue';
import type { ChatConversationHandle } from '@es-agentflow/acorn-ui-elements';

export function useConversationHeader(props: { hideHeader?: boolean }) {
  const panel = shallowRef<ChatConversationHandle>();
  watchEffect(() => panel.value?.setHeaderHidden?.(Boolean(props.hideHeader)));
  return panel;
}
