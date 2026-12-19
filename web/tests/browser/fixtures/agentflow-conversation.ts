import { fixtureSession } from "../../fixtures/workspace-session.ts";
import { createApp, h, ref } from 'vue';
import AgentFlowConversation from '../../../src/components/chat/AgentFlowConversation.vue';
import '@esconsulting-io/acorn-ui-elements/styles.css';
import '../../../src/theme.css';

const params = new URLSearchParams(location.search);
const conversationId = ref(params.get('conversation') ?? '');
const otherId = params.get('other') ?? '';
const conversation = ref<InstanceType<typeof AgentFlowConversation>>();
const infoExample = params.has('info-example');
const showConversationInfo = ref(false);
const bearer = infoExample
  ? 'fixture.' + btoa(JSON.stringify({ scope: 'agentflow:admin' })).replace(/=+$/, '') + '.signature'
  : 'fixture-token';
const client = fixtureSession({
  endpoint: location.origin + '/fixture-sdk',
  extra_headers: { 'x-agentflow-tenant': params.get('tenant') ?? '' },
  strategy: {
    headers: async () => ({ Authorization: 'Bearer ' + bearer }),
    refresh: async () => {},
  },
});

createApp({
  render: () => [
    h('div', [
      h('button', {
        onClick: () => conversation.value?.requestLeave(() => { conversationId.value = otherId; }),
      }, 'Open another conversation'),
      ...(infoExample ? [h('button', {
        onClick: () => { showConversationInfo.value = !showConversationInfo.value; },
      }, 'Toggle conversation info')] : []),
    ]),
    h(AgentFlowConversation, { ref: conversation, client, conversationId: conversationId.value, showConversationInfo: showConversationInfo.value }),
  ],
}).mount('#app');
