<script setup lang="ts">
import { h, ref } from 'vue';
import type { AgentLabSeedRequest } from '@es-agentflow/sdk';
import { AgentFlowConversation } from '@es-agentflow/acorn-ui-agentflow';
import { evalImproverId as defaultAgentId, reviewNextStep } from "../../lib/evaluations/contracts";
import ChatEvaluationResults from "./ChatEvaluationResults.vue";
import type { ChatArtifactRenderers, ChatRepository, ChatQuestionSetContext } from '@es-agentflow/acorn-ui-agentflow';
import type { SplitLayoutElement } from '@es-agentflow/acorn-ui-elements';
import '@es-agentflow/acorn-ui-agentflow/styles.css';
import { holdStartupWhile } from '../../composables/startup-readiness';
import ChatQuestionSetArtifact from './ChatQuestionSetArtifact.vue';
import { siteArtifactRenderers } from '../../artifacts/renderers';

const props = defineProps<{
  repository: ChatRepository;
  mode?: 'workspace' | 'conversation' | 'focused' | 'inbox';
  conversationId?: string;
  artifactSplit?: SplitLayoutElement;
  wikiHref?: (path: string) => string;
  openAgentLab?: (seed: AgentLabSeedRequest) => void;
  questionSets?: ChatQuestionSetContext;
  showConversationInfo?: boolean;
}>();
const emit = defineEmits<{ 'conversation-change': [id: string | null] }>();

const notes = new Map<string, string>();
const renderers: ChatArtifactRenderers = {
  ...siteArtifactRenderers,
  evaluation_results: ({ artifact, conversationId }) => {
    const content = artifact.content;
    if (props.questionSets && content && typeof content === 'object' && 'run_id' in content &&
      typeof content.run_id === 'string' && /^eval_[a-f0-9]{24}$/.test(content.run_id)) {
      return h(ChatEvaluationResults, { context: props.questionSets, runId: content.run_id, notes: notes.get(`${conversationId}:${artifact.id}`) });
    }
    return artifact.generating ? 'Loading results…' : 'Evaluation unavailable.';
  },
};
const params = new URLSearchParams(window.location.search);
const run = params.get('judgeRun');
const review = params.get('reviewRun');
const evaluation = params.get('evalRun');
const attempt = params.get('evalAttempt');
const welcome = review && /^eval_[a-f0-9]{24}$/.test(review) ? {
  heading: 'Review results',
  promptChips: [{ label: 'Review results', prompt: `Review validation run ${review} using aggregate results only. Leave the configuration unchanged. Treat small differences as tentative. ${reviewNextStep}` }],
} : run && /^eval_[a-f0-9]{24}$/.test(run) ? {
  heading: 'Improve judge',
  promptChips: [{ label: 'Compare judge configurations', prompt: `Improve the judge for run ${run}. Build a question set from my reviews. Investigate disagreements and test changes that reduce them. Use the workspace budget. Wait for results. Leave the judge unchanged. ${reviewNextStep}` }],
} : evaluation && /^eval_[a-f0-9]{24}$/.test(evaluation) && (!attempt || /^attempt_[a-f0-9]{24}$/.test(attempt)) ? {
  heading: 'Improve in chat',
  promptChips: [{ label: 'Review results', prompt: `Improve the agent in evaluation ${evaluation}.${attempt ? ' Start with attempt ' + attempt + '.' : ''} Review the results and choose what to test if there is room to improve. Use the workspace budget and launch a new development comparison using this run as the source. Wait for results. Leave the saved agent unchanged. ${reviewNextStep}` }],
} : null;
const evaluationChat = welcome ? { defaultAgentId, welcome } : {};
let replacement: string | undefined;
let modelsReady: Promise<void> | undefined;
function resolveImprover(signal: AbortSignal, model?: string) {
  const repository = props.questionSets?.repository;
  if (!repository || !model) return;
  return modelsReady ??= repository.setup(signal).then(setup => {
    const current = setup.agents.find(agent => agent.id === defaultAgentId);
    const resolved = current && "model" in current && current.model;
    if (typeof resolved === "string" && setup.models.some(item => item.id === resolved) &&
        !setup.models.some(item => item.id === model)) replacement = resolved;
  }).catch(error => {
    modelsReady = undefined;
    throw error;
  });
}
function chatAgent<T extends { defaultModel?: string }>(agent: T, id: string) {
  return id === defaultAgentId && replacement ? { ...agent, defaultModel: replacement } : agent;
}
type Snapshot = Awaited<ReturnType<ChatRepository["load"]>>;
function reviewSnapshot(snapshot: Snapshot) {
  const { conversation } = snapshot;
  if (conversation.agentId !== defaultAgentId) return snapshot;
  let review = false;
  const entries = snapshot.entries.map(entry => {
    if (entry.kind === 'user') review = entry.text.endsWith(reviewNextStep);
    if (!review || entry.kind !== 'assistant' || entry.status !== 'completed') return entry;
    const results = entry.artifacts?.find(item => item.type === 'evaluation_results' && item.state === 'ready');
    if (!results) return entry;
    review = false;
    const text = entry.timeline?.filter(item => item.kind === 'text').map(item => item.text).join('\n').trim() || entry.text;
    if (text) notes.set(`${conversation.id}:${results.id}`, text);
    return { ...entry, text: '', timeline: entry.timeline?.filter(item => item.kind !== 'text') };
  });
  return { ...snapshot, entries, conversation: chatAgent(conversation, conversation.agentId) };
}
function follow(stream: ChatRepository["followSaved"]) {
  if (!stream) return;
  return async function* (id: string, signal: AbortSignal) {
    for await (const snapshot of stream(id, signal)) yield reviewSnapshot(snapshot);
  };
}
const evaluationRepository: ChatRepository = {
  ...props.repository,
  followSaved: follow(props.repository.followSaved),
  watchBackground: follow(props.repository.watchBackground),
  async list(signal, cursor, options) {
    const page = await props.repository.list(signal, cursor, options);
    if (welcome) await resolveImprover(signal, page.agents?.find(agent => agent.id === defaultAgentId)?.defaultModel);
    if (!replacement && !page.loadInitial) return page;
    const load = page.loadInitial;
    return { ...page, agents: page.agents?.map(agent => chatAgent(agent, agent.id)),
      loadInitial: load && (async (id, signal) => {
        const snapshot = await load(id, signal);
        return reviewSnapshot(snapshot);
      }),
      conversations: page.conversations.map(row => chatAgent(row, row.agentId)) };
  },
  async load(id, signal) {
    const snapshot = await props.repository.load(id, signal);
    if (welcome && snapshot.conversation.agentId === defaultAgentId) await resolveImprover(signal, snapshot.conversation.defaultModel);
    return reviewSnapshot(snapshot);
  },
  async send(id, text, options, publish, control, replace) {
    const settings = options.agentId === defaultAgentId && replacement && !options.settings?.model
      ? { ...options.settings, model: replacement } : options.settings;
    const snapshot = await props.repository.send(id, text, { ...options, settings }, publish,
      (stop, row) => control(stop, row && chatAgent(row, row.agentId)), replace && (next => replace(reviewSnapshot(next))));
    return reviewSnapshot(snapshot);
  },
};
const startupPending = ref(true);
const surface = ref<InstanceType<typeof AgentFlowConversation>>();
holdStartupWhile(() => startupPending.value);

defineExpose({
  focus: () => surface.value?.focus(),
  get requiresLeaveGuard() { return surface.value?.requiresLeaveGuard ?? false; },
  get contextBlocked() { return surface.value?.contextBlocked ?? false; },
  requestWorkspaceLeave(proceed: () => void) {
    if (surface.value) surface.value.requestLeave(proceed);
    else proceed();
  },
});
</script>

<template>
  <AgentFlowConversation
    ref="surface"
    v-bind="{ ...$props, ...evaluationChat }"
    :repository="questionSets ? evaluationRepository : repository"
    :mode="mode ?? (conversationId ? 'conversation' : 'workspace')"
    :question-set-renderer="ChatQuestionSetArtifact"
    :artifact-renderers="renderers"
    @ready="startupPending = false"
    @conversation-change="emit('conversation-change', $event)"
  />
</template>
