import {
  ChatSendRejectedError,
  ChatSessionChangedError,
  type ChatAgentChoice,
  type ChatArtifact,
  type ChatArtifactRef,
  type ChatEntry,
  type ChatFileReceipt,
  type ChatMentionChoice,
  type ChatModelChoice,
  type ChatRepository,
  type ChatSnapshot,
  type ChatSummary,
  type ChatTurnItem,
} from './live-chat.ts';
import { projectQuestionSetDraft, questionSetRequest } from './chat-question-set.ts';

interface StoredConversation {
  summary: ChatSummary;
  entries: ChatEntry[];
}

const demoAgents: readonly ChatAgentChoice[] = [
  { id: 'avery', name: 'Avery', defaultModel: 'claude-sonnet-4-6' },
  { id: 'morgan', name: 'Morgan', defaultModel: 'gpt-5' },
];

const demoModels: readonly ChatModelChoice[] = [
  { id: 'claude-sonnet-4-6', name: 'Claude Sonnet 4.6', reasoningEfforts: ['low', 'medium', 'high'] },
  { id: 'gpt-5', name: 'GPT-5', reasoningEfforts: ['low', 'medium', 'high'] },
  { id: 'gemini-2.5-pro', name: 'Gemini 2.5 Pro', reasoningEfforts: ['low', 'medium'] },
];

const demoMentions: readonly ChatMentionChoice[] = [
  {
    value: 'project:launch-plan',
    label: 'Launch Plan',
    target: { kind: 'context', reference: { ref_system: 'workspace', ref_type: 'project', ref_id: 'launch-plan', label: 'Launch Plan' } },
  },
  {
    value: 'doc:review-checklist',
    label: 'Review Checklist',
    target: { kind: 'context', reference: { ref_system: 'workspace', ref_type: 'document', ref_id: 'review-checklist', label: 'Review Checklist' } },
  },
  {
    value: 'customer:acme-corp',
    label: 'Acme Corp',
    target: { kind: 'context', reference: { ref_system: 'crm', ref_type: 'customer', ref_id: 'acme-corp', label: 'Acme Corp' } },
  },
];
const demoSlashMentions: readonly ChatMentionChoice[] = [
  {
    value: 'knowledge-base:product', label: 'Product knowledge', group: 'Knowledge bases',
    target: { kind: 'knowledge-base', id: 'product' },
  },
  {
    value: 'file:roadmap', label: 'Roadmap.pdf', group: 'Files',
    target: { kind: 'attachment', id: 'demo-roadmap' },
  },
];

const deliveryPlanMarkdown = [
  '# Delivery plan',
  '',
  '1. **Review** — Inspect the supplied launch notes and confirm milestones.',
  '2. **Draft** — Prepare the delivery draft with clear ownership for each workstream.',
  '3. **Verify** — Validate the checklist before sharing externally.',
].join('\n');

function cloneEntry(entry: ChatEntry): ChatEntry {
  return structuredClone(entry);
}

function cloneSnapshot(stored: StoredConversation): ChatSnapshot {
  let requestUserId: string | undefined;
  return {
    conversation: { ...stored.summary },
    entries: stored.entries.map(source => {
      const entry = cloneEntry(source);
      if (entry.kind === 'user') {
        requestUserId = entry.id;
        entry.savedMessage ??= {};
      } else if (entry.kind === 'assistant') {
        entry.savedMessage = { requestUserId, ...entry.savedMessage };
      }
      return entry;
    }),
    infoAccess: { ownerId: 'demo-owner', ownerName: 'Alex Morgan', ...(stored.entries.length ? { contextUtilization: 7.4 } : {}) },
  };
}

export function createDemoChatRepository(contextKey: string): ChatRepository {
  let alive = true;
  let sequence = 0;
  const activeSends = new Map<string, () => void>();
  const uploadedFiles = new Map<string, ChatFileReceipt>();
  const questionSetLinks = new Map<string, string>();
  const artifacts = new Map<string, ChatArtifact>([
    [
      'research:delivery-plan',
      {
        id: 'delivery-plan',
        type: 'report',
        title: 'Delivery plan',
        content: { content: deliveryPlanMarkdown },
        generating: false,
      },
    ],
  ]);

  const order: string[] = ['delivery', 'research'];
  const conversations = new Map<string, StoredConversation>([
    [
      'delivery',
      {
        summary: {
          id: 'delivery',
          title: 'Delivery review',
          agentId: 'avery',
          agentName: 'Avery',
          defaultModel: 'claude-sonnet-4-6',
          canSend: true,
          canSwitchAgent: true,
          active: false,
        },
        entries: [],
      },
    ],
    [
      'research',
      {
        summary: {
          id: 'research',
          title: 'Research with Morgan',
          agentId: 'morgan',
          agentName: 'Morgan',
          defaultModel: 'gpt-5',
          canSend: true,
          canSwitchAgent: true,
          active: false,
        },
        entries: [
          {
            id: 'research-user-1',
            kind: 'user',
            text: 'Review the supplied launch notes.',
            status: 'completed',
          },
          {
            id: 'research-tool-1',
            kind: 'tool',
            name: 'Read supplied notes',
            parentId: 'research-assistant-1',
            callId: 'research-tool-1',
            input: JSON.stringify({ source: 'launch notes' }),
            text: 'The supplied notes contain review, draft and verification stages.',
            status: 'completed',
          },
          {
            id: 'research-agent-1',
            kind: 'agent',
            name: 'Consult Avery',
            parentId: 'research-assistant-1',
            callId: 'research-agent-1',
            input: 'Review the supplied context.',
            text: 'The checklist agrees with the delivery notes.',
            status: 'completed',
          },
          {
            id: 'research-assistant-1',
            kind: 'assistant',
            name: 'Morgan',
            agentId: 'morgan',
            callId: 'research-assistant-1',
            text: 'The launch notes agree with the review checklist. The supplied plan keeps review, drafting and verification separate.',
            timeline: [
              { kind: 'call', callId: 'research-tool-1' },
              { kind: 'call', callId: 'research-agent-1' },
              { kind: 'text', text: 'The launch notes agree with the review checklist. The supplied plan keeps review, drafting and verification separate.' },
            ],
            status: 'completed',
            artifacts: [
              {
                id: 'delivery-plan',
                type: 'report',
                title: 'Delivery plan',
                state: 'ready',
              },
            ],
          },
        ],
      },
    ],
  ]);

  function ensureAlive(signal?: AbortSignal) {
    if (!alive) throw new ChatSessionChangedError();
    signal?.throwIfAborted();
  }

  function summaryList(): ChatSummary[] {
    return order
      .map(id => conversations.get(id))
      .filter((item): item is StoredConversation => Boolean(item))
      .map(item => ({ ...item.summary }));
  }

  return {
    key: `demo-chat:${contextKey}`,
    async list(signal, _cursor, options) {
      ensureAlive(signal);
      return {
        conversations: options?.history === false ? [] : summaryList(),
        nextCursor: null,
        agent: demoAgents[0]!,
        agents: demoAgents,
      };
    },
    async listSavedConversations(signal) {
      ensureAlive(signal);
      return summaryList();
    },
    async renameConversation(id, title, signal) {
      ensureAlive(signal);
      const stored = conversations.get(id);
      if (!stored?.summary.canSend) throw new Error('Conversation unavailable.');
      stored.summary.title = title;
    },
    async archiveConversation(id, signal) {
      ensureAlive(signal);
      const stored = conversations.get(id);
      if (!stored?.summary.canSend) throw new Error('Conversation unavailable.');
      const index = order.indexOf(id);
      if (index >= 0) order.splice(index, 1);
    },
    async deleteConversation(id, signal) {
      ensureAlive(signal);
      const stored = conversations.get(id);
      if (!stored?.summary.canSend) throw new Error('Conversation unavailable.');
      conversations.delete(id);
      const index = order.indexOf(id);
      if (index >= 0) order.splice(index, 1);
    },
    async load(id, signal) {
      ensureAlive(signal);
      const stored = conversations.get(id);
      if (!stored) throw new Error('Conversation unavailable.');
      return cloneSnapshot(stored);
    },
    async info(id, signal) {
      ensureAlive(signal);
      const stored = conversations.get(id);
      if (!stored) return null;
      return {
        ownerId: 'demo-owner',
        cost: stored.entries.length ? '0.06' : '0',
        messages: stored.entries.filter(entry => entry.kind === 'user' || entry.kind === 'assistant').length,
        toolCalls: stored.entries.filter(entry => entry.kind === 'tool' || entry.kind === 'agent').length,
        artifacts: [...artifacts.keys()].filter(key => key.startsWith(id + ':')).length,
        durationSeconds: stored.entries.length ? 897 : 0,
      };
    },
    async messageFeedback(id, messageId, feedback, signal) {
      ensureAlive(signal);
      const stored = conversations.get(id);
      const entry = stored?.entries.find(item => item.kind === 'assistant' && item.id === messageId && item.status === 'completed');
      if (!stored?.summary.canSend || !entry) throw new Error('Response unavailable.');
      entry.savedMessage = { ...entry.savedMessage, feedback };
    },
    async deleteFromMessage(id, messageId, signal) {
      ensureAlive(signal);
      const stored = conversations.get(id);
      const index = stored?.entries.findIndex(entry => entry.kind === 'user' && entry.id === messageId) ?? -1;
      if (!stored?.summary.canSend || stored.summary.active || index < 0) throw new Error('Message unavailable.');
      stored.entries.splice(index);
      return cloneSnapshot(stored);
    },
    questionSets: {
      async readLink(conversationId, artifactId, signal) {
        ensureAlive(signal);
        if (!conversations.has(conversationId)) throw Error('Conversation unavailable.');
        return { canSave: true, setId: questionSetLinks.get(conversationId + ':' + artifactId) };
      },
      async saveLink(conversationId, artifactId, setId, signal) {
        ensureAlive(signal);
        if (!conversations.has(conversationId)) throw Error('Conversation unavailable.');
        questionSetLinks.set(conversationId + ':' + artifactId, setId);
      },
    },
    async artifact(conversationId, id, signal) {
      ensureAlive(signal);
      const stored = artifacts.get(`${conversationId}:${id}`);
      if (!stored) throw new Error('Artifact unavailable.');
      return structuredClone(stored);
    },
    async models(signal) {
      ensureAlive(signal);
      return demoModels.map(model => ({ ...model, reasoningEfforts: [...model.reasoningEfforts] }));
    },
    async mentions(_agentId, query, signal, trigger) {
      ensureAlive(signal);
      const normalized = query.trim().toLocaleLowerCase();
      const available = trigger === '/' ? demoSlashMentions : demoMentions;
      const choices = available.filter(choice => choice.label.toLocaleLowerCase().includes(normalized));
      return trigger ? { choices } : choices;
    },
    files: {
      async policy(signal) {
        ensureAlive(signal);
        return { maxBytes: 10 * 1024 * 1024, maxCount: 10 };
      },
      async upload(file, _owner, signal) {
        ensureAlive(signal);
        const id = `demo-file-${++sequence}`;
        const receipt: ChatFileReceipt = { id, name: file.name, size: file.size, status: 'ready' };
        uploadedFiles.set(id, receipt);
        return { ...receipt };
      },
      async status(id, _agentId, signal) {
        ensureAlive(signal);
        const receipt = uploadedFiles.get(id);
        if (!receipt) throw new Error('Uploaded file unavailable.');
        return { ...receipt };
      },
    },
    send(id, text, options, publish, control) {
      return new Promise<ChatSnapshot>((resolve, reject) => {
        if (!alive) {
          reject(new ChatSessionChangedError());
          return;
        }
        if (options.signal.aborted) {
          reject(new DOMException('Aborted', 'AbortError'));
          return;
        }
        if (activeSends.has(id)) {
          reject(new ChatSendRejectedError());
          return;
        }

        const agent = demoAgents.find(item => item.id === options.agentId);
        if (!agent) {
          reject(new ChatSendRejectedError());
          return;
        }
        const peer = demoAgents.find(item => item.id !== agent.id) ?? demoAgents[1]!;
        let stored = conversations.get(id);
        if (!stored) {
          if (!options.create) {
            reject(new ChatSendRejectedError());
            return;
          }
          const title = text.trim().slice(0, 48) || 'Attachment review';
          stored = {
            summary: {
              id,
              title,
              agentId: agent.id,
              agentName: agent.name,
              defaultModel: agent.defaultModel,
              canSend: true,
              canSwitchAgent: true,
              active: true,
            },
            entries: [],
          };
          conversations.set(id, stored);
          order.unshift(id);
        } else {
          if (stored.summary.agentId !== agent.id && stored.summary.agentId !== options.switchFromAgentId) {
            reject(new ChatSendRejectedError());
            return;
          }
          const nextTitle = stored.entries.length === 0 && text.trim() ? text.trim().slice(0, 48) : stored.summary.title;
          stored.summary = {
            ...stored.summary, title: nextTitle, active: true,
            agentId: agent.id, agentName: agent.name, defaultModel: agent.defaultModel,
          };
        }

        const conversation = stored;
        const baseEntries = (() => {
          if (!options.regenerateAfter) return conversation.entries.map(cloneEntry);
          const anchor = conversation.entries.findIndex(entry => entry.id === options.regenerateAfter);
          if (anchor < 0) return conversation.entries.map(cloneEntry);
          return conversation.entries.slice(0, anchor + 1).map(cloneEntry);
        })();

        const responseId = `${options.messageId}:response`;
        const draftingQuestionSet = questionSetRequest(text);
        const toolId = `${options.messageId}:tool`;
        const subAgentId = `${options.messageId}:agent`;
        const artifactId = `delivery-plan-${++sequence}`;
        const artifactRef: ChatArtifactRef = {
          id: artifactId,
          type: 'report',
          title: 'Delivery plan',
          state: 'ready',
        };
        artifacts.set(`${conversation.summary.id}:${artifactId}`, {
          id: artifactId,
          type: 'report',
          title: 'Delivery plan',
          content: { content: deliveryPlanMarkdown },
          generating: false,
        });

        const userEntry: ChatEntry = {
          id: options.messageId,
          kind: 'user',
          text,
          status: 'completed',
          attachments: options.settings?.attachments,
        };
        const toolEntry: ChatEntry = {
          id: toolId,
          kind: 'tool',
          name: 'Read supplied notes',
          parentId: responseId,
          callId: toolId,
          input: JSON.stringify({ source: 'launch notes' }),
          text: '',
          status: 'pending',
          progress: { phase: 'working', detail: 'Checking launch notes' },
        };
        const agentEntry: ChatEntry = {
          id: subAgentId,
          kind: 'agent',
          name: `Consult ${peer.name}`,
          parentId: responseId,
          callId: subAgentId,
          input: 'Review the supplied context.',
          text: '',
          status: 'pending',
        };
        let agentPublished = false;
        const buildTimeline = (responseText: string): ChatTurnItem[] => [
          { kind: 'call', callId: toolId },
          ...(agentPublished ? [{ kind: 'call' as const, callId: subAgentId }] : []),
          ...(responseText ? [{ kind: 'text' as const, text: responseText }] : []),
        ];
        const assistantEntry: ChatEntry = {
          id: responseId,
          kind: 'assistant',
          name: agent.name,
          agentId: agent.id,
          model: options.settings?.turnModel,
          callId: responseId,
          text: '',
          timeline: buildTimeline(''),
          status: 'pending',
        };

        let finished = false;
        const timers: ReturnType<typeof setTimeout>[] = [];
        const clearAll = () => {
          for (const timer of timers) clearTimeout(timer);
          timers.length = 0;
          activeSends.delete(conversation.summary.id);
          options.signal.removeEventListener('abort', onAbort);
        };

        const finalize = (cancelled: boolean) => {
          if (finished) return;
          finished = true;
          clearAll();
          conversation.summary = { ...conversation.summary, active: false };
          const finalTool: ChatEntry = cancelled && toolEntry.status === 'pending'
            ? { ...toolEntry, status: 'cancelled', progress: undefined }
            : { ...toolEntry, status: 'completed', progress: undefined, text: toolEntry.text || 'The supplied notes contain review, draft and verification stages.' };
          const finalAgent: ChatEntry | null = !agentPublished
            ? null
            : cancelled && agentEntry.status === 'pending'
              ? { ...agentEntry, status: 'cancelled' }
              : { ...agentEntry, status: 'completed', text: agentEntry.text || 'The checklist agrees with the delivery notes.' };
          const finalText = cancelled ? assistantEntry.text : draftingQuestionSet
            ? [
              'I drafted a question set for reviewing the delivery checklist.',
              '```question-set',
              JSON.stringify({ name: 'Delivery checklist evaluation', questions: [
                { turns: [{ question: 'What should the team do before preparing the delivery draft?', expected_answer: 'Review the evidence and the supplied launch notes.' }] },
                { turns: [{ question: 'What is the final stage in the delivery checklist?', expected_answer: 'Verify the draft against the delivery checklist.' }] },
              ] }),
              '```',
            ].join('\n')
            : 'The delivery plan is ready: review the evidence, prepare the draft, then verify it.';
          const finalAssistant = projectQuestionSetDraft({
            ...assistantEntry,
            text: finalText,
            timeline: buildTimeline(finalText),
            status: cancelled ? 'cancelled' : 'completed',
            savedMessage: { timestamp: new Date().toISOString(), requestUserId: options.regenerateAfter ?? options.messageId },
            ...(cancelled || draftingQuestionSet ? {} : { artifacts: [artifactRef] }),
          });
          const appended: ChatEntry[] = [];
          const modelChange = options.settings?.modelChange;
          if (modelChange) {
            appended.push({
              id: `ctx_chat_configuration_${options.messageId}_model`, kind: 'notice',
              text: modelChange.text, status: 'completed',
              checkpoint: { type: 'event', kind: 'configuration', provider: modelChange.provider, modelId: modelChange.to.id, timestamp: Date.now() },
            });
          }
          if (!options.regenerateAfter) appended.push({
            ...userEntry,
            savedMessage: { timestamp: new Date().toISOString(), attachmentIds: options.settings?.attachmentIds, mentions: options.settings?.mentions },
          });
          appended.push(finalTool);
          if (finalAgent) appended.push(finalAgent);
          appended.push(finalAssistant);
          if (cancelled) appended.push({
            id: options.messageId + ':stopped', kind: 'notice', status: 'completed', text: 'Response stopped.',
            checkpoint: { type: 'event', kind: 'cancelled', trigger: 'user_cancellation', timestamp: Date.now() },
          });
          conversation.entries = [...baseEntries, ...appended];
          resolve(cloneSnapshot(conversation));
        };

        const abortSend = (reason: Error) => {
          if (finished) return;
          finished = true;
          clearAll();
          conversation.summary = { ...conversation.summary, active: false };
          reject(reason);
        };

        const onAbort = () => abortSend(new DOMException('Aborted', 'AbortError'));

        activeSends.set(conversation.summary.id, () => abortSend(new ChatSessionChangedError()));
        options.signal.addEventListener('abort', onAbort, { once: true });
        options.onAccepted?.();
        control(async () => finalize(true), { ...conversation.summary });

        const schedule = (delay: number, work: () => void) => {
          const timer = setTimeout(() => {
            if (!alive || finished || options.signal.aborted) return;
            work();
          }, delay);
          timers.push(timer);
        };

        publish(cloneEntry(toolEntry));
        publish(cloneEntry(assistantEntry));

        schedule(350, () => {
          toolEntry.status = 'completed';
          toolEntry.progress = undefined;
          toolEntry.text = 'The supplied notes contain review, draft and verification stages.';
          agentPublished = true;
          assistantEntry.text = 'I’m reviewing the supplied delivery notes.';
          assistantEntry.timeline = buildTimeline(assistantEntry.text);
          publish(cloneEntry(toolEntry));
          publish(cloneEntry(agentEntry));
          publish(cloneEntry(assistantEntry));
        });

        schedule(800, () => {
          agentEntry.status = 'completed';
          agentEntry.text = 'The checklist agrees with the delivery notes.';
          assistantEntry.text = `The checklist has three clear stages. ${peer.name} confirmed the supporting context.`;
          assistantEntry.timeline = buildTimeline(assistantEntry.text);
          publish(cloneEntry(agentEntry));
          publish(cloneEntry(assistantEntry));
        });

        schedule(1400, () => {
          assistantEntry.text = 'The review is ready. Open the delivery plan to inspect each stage.';
          assistantEntry.timeline = buildTimeline(assistantEntry.text);
          assistantEntry.artifacts = [artifactRef];
          publish(cloneEntry(assistantEntry));
        });

        schedule(2000, () => finalize(false));
      });
    },
    retire() {
      if (!alive) return;
      alive = false;
      for (const abort of [...activeSends.values()]) abort();
      activeSends.clear();
    },
  };
}
