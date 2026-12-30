<script setup lang="ts">
import { computed, h, inject, ref } from 'vue';
import type { AgentLabSeedRequest } from '@es-agentflow/sdk';
import { AgentFlowConversation } from '@es-agentflow/acorn-ui-agentflow';
import { evalImproverId as defaultAgentId, reviewNextStep } from "../../lib/evaluations/contracts";
import { followReview } from "../../lib/evaluations/follow-review";
import ChatEvaluationResults from "./ChatEvaluationResults.vue";
import type { ChatArtifactRenderers, ChatRepository, ChatQuestionSetContext } from '@es-agentflow/acorn-ui-agentflow';
import { formatModelName, withModelLabels, type SplitLayoutElement } from '@es-agentflow/acorn-ui-elements';
import '@es-agentflow/acorn-ui-agentflow/styles.css';
import { holdStartupWhile } from '../../composables/startup-readiness';
import { rendererKey } from '../../elements/host';
import ChatQuestionSetArtifact from './ChatQuestionSetArtifact.vue';
import { sharedArtifactRenderers } from '../../artifacts/shared-renderers';

const createRenderers = inject(rendererKey, sharedArtifactRenderers);

const props = defineProps<{
  repository: ChatRepository;
  artifactRenderers?: ChatArtifactRenderers;
  mode?: 'workspace' | 'conversation' | 'focused' | 'inbox';
  conversationId?: string;
  artifactSplit?: SplitLayoutElement;
  wikiHref?: (path: string) => string;
  openAgentLab?: (seed: AgentLabSeedRequest) => void;
  questionSets?: ChatQuestionSetContext;
  showConversationInfo?: boolean;
}>();
const emit = defineEmits<{ ready: []; 'conversation-change': [id: string | null] }>();

const defaults = createRenderers(props.repository);
const renderers = computed<ChatArtifactRenderers>(() => ({
  evaluation_results: ({ artifact }) => {
    const content = artifact.content;
    if (props.questionSets && content && typeof content === 'object' && 'run_id' in content &&
      typeof content.run_id === 'string' && /^eval_[a-f0-9]{24}$/.test(content.run_id)) {
      return h(ChatEvaluationResults, { context: props.questionSets, runId: content.run_id });
    }
    return artifact.generating ? 'Loading results…' : 'Evaluation unavailable.';
  },
  ...defaults,
  ...props.artifactRenderers,
}));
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
const createdAgentId = !welcome && props.mode === 'focused' && !props.conversationId ? params.get('agent') : null;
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
function withImproverModel(snapshot: Snapshot) {
  const { conversation } = snapshot;
  return { ...snapshot, conversation: chatAgent(conversation, conversation.agentId) };
}
function follow(stream: ChatRepository["followSaved"]) {
  if (!stream) return;
  return async function* (id: string, signal: AbortSignal) {
    for await (const snapshot of stream(id, signal)) yield withImproverModel(snapshot);
  };
}
const evaluationRepository: ChatRepository = {
  ...props.repository,
  followSaved: follow(evaluation && props.repository.followSaved
    ? (id, signal) => followReview(props.repository, id, signal)
    : props.repository.followSaved),
  watchBackground: follow(props.repository.watchBackground),
  async list(signal, cursor, options) {
    const page = await props.repository.list(signal, cursor, options);
    if (createdAgentId) {
      const agent = page.agents?.find(item => item.id === createdAgentId);
      if (!agent) throw new Error('The new agent is unavailable for chat.');
      return page;
    }
    await resolveImprover(signal, page.agents?.find(agent => agent.id === defaultAgentId)?.defaultModel);
    if (!replacement) return page;
    const load = page.loadInitial;
    return { ...page, agents: page.agents?.map(agent => chatAgent(agent, agent.id)),
      loadInitial: load && (async (id, signal) => {
        const snapshot = await load(id, signal);
        return withImproverModel(snapshot);
      }),
      conversations: page.conversations.map(row => chatAgent(row, row.agentId)) };
  },
  async load(id, signal) {
    const snapshot = await props.repository.load(id, signal);
    if (snapshot.conversation.agentId === defaultAgentId) await resolveImprover(signal, snapshot.conversation.defaultModel);
    return withImproverModel(snapshot);
  },
  async send(id, text, options, publish, control, replace) {
    const settings = options.agentId === defaultAgentId && replacement && !options.settings?.model
      ? { ...options.settings, model: replacement } : options.settings;
    const snapshot = await props.repository.send(id, text, { ...options, settings }, publish,
      (stop, row) => control(stop, row && chatAgent(row, row.agentId)), replace && (next => replace(withImproverModel(next))));
    return withImproverModel(snapshot);
  },
};
const startupPending = ref(true);
function focusedRepository(repository: ChatRepository): ChatRepository {
  let catalog: ReturnType<ChatRepository['list']> | undefined;
  return {
    ...repository,
    list(...args) {
      catalog = repository.list(...args);
      return catalog;
    },
    async load(id, signal) {
      const snapshot = await repository.load(id, signal);
      const { conversation } = snapshot;
      if (conversation.defaultModel) return snapshot;
      const agent = (await catalog)?.agents?.find(item => item.id === conversation.agentId);
      return agent?.defaultModel
        ? { ...snapshot, conversation: { ...conversation, defaultModel: agent.defaultModel } }
        : snapshot;
    },
  };
}
const source = welcome || createdAgentId ? evaluationRepository : props.repository;
const listModels = source.models?.bind(source);
const chatRepository: ChatRepository = !listModels ? source : {
  ...source,
  async models(signal) {
    const models = await listModels(signal);
    const choices = models.map(choice => ({
      choice, model: choice.id, provider: choice.provider, label: formatModelName(choice.id, choice.name),
    }));
    const routes = new Map<string, typeof choices>();
    for (const row of choices) {
      const key = JSON.stringify([row.provider, row.label.toLowerCase()]);
      const matches = routes.get(key);
      if (matches) matches.push(row);
      else routes.set(key, [row]);
    }
    for (const matches of routes.values()) {
      if (matches.length > 1) for (const row of matches) row.label = `${row.model} · ${row.label}`;
    }
    return withModelLabels(choices).map(({ choice, label }) => ({ ...choice, name: label }));
  },
};
const focusedChat = focusedRepository(chatRepository);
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
    v-bind="$props"
    :default-agent-id="welcome ? defaultAgentId : createdAgentId ?? undefined"
    :welcome="welcome ?? undefined"
    :repository="mode === 'focused' ? focusedChat : chatRepository"
    :mode="mode ?? (conversationId ? 'conversation' : 'workspace')"
    :question-set-renderer="ChatQuestionSetArtifact"
    :artifact-renderers="renderers"
    @ready="startupPending = false; emit('ready')"
    @conversation-change="emit('conversation-change', $event)"
  />
</template>
