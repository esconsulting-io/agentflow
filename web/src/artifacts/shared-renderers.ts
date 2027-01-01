import CodeExecutionResult, { codeExecutionResult } from './CodeExecutionResult.vue';
import PresentationDeck from './PresentationDeck.vue';
import { deck } from './deck';
import { invitation } from './invitation';
import ToolPreview, { toolDraft } from './ToolPreview.vue';
import SkillPreview from './SkillPreview.vue';
import { parseSkillDraft } from '../lib/responses/skills';
import EmailDraft, { type PendingEmail } from './EmailDraft.vue';
import { AcornReferenceTable, type ChatRepository } from '@es-agentflow/acorn-ui-agentflow';
import RendererDraft from './RendererDraft.vue';
import { z } from 'zod';
import ResourceDraft from './ResourceDraft.vue';
import InvitationDraft from './InvitationDraft.vue';
import Recommendations from './Recommendations.vue';
import WorkItemDraft from './WorkItemDraft.vue';
import { h, inject } from 'vue';
import { brandFontKey } from '../lib/brand-fonts';
import type { ChatArtifactRenderers } from '@es-agentflow/acorn-ui-agentflow';

const addresses = z.union([z.string(), z.array(z.string())]).nullish();
const emailDraft = z.object({
  to: addresses, cc: addresses, bcc: addresses, reply_to_email_id: z.string().nullish(), reply_all: z.boolean().optional(), subject: z.string(), body: z.string(),
  attachments: z.array(z.object({
    file_id: z.string().nullish(), size: z.number().int().nonnegative().nullish(), name: z.string().min(1), type: z.string().nullish(), content_type: z.string().nullish(),
  })).nullish(),
});

const agentDraft = z.object({
  definition: z.looseObject({
    name: z.string().min(1), label: z.string().nullish(), description: z.string().optional(),
    llm_config: z.looseObject({}).nullish(),
    available: z.boolean().optional(), max_turns: z.number().optional(),
    block_mutations: z.array(z.looseObject({ body: z.string() })).optional(),
  }),
});
const knowledgeBaseDraft = z.object({
  definition: z.strictObject({
    name: z.string().min(1).max(255), description: z.string().min(1), icon: z.string().default('book'),
    tags: z.array(z.string()).max(20).default([]),
    source: z.discriminatedUnion('type', [
      z.object({ type: z.literal('website'), url: z.string().min(1),
        max_crawl_pages: z.number().int().min(1).max(100).default(20),
        max_crawl_depth: z.number().int().min(0).max(10).default(3) }),
      z.object({ type: z.literal('files'), file_ids: z.array(z.uuid()).min(1).max(10) }),
    ]),
  }),
});
export type KnowledgeBaseDefinition = z.infer<typeof knowledgeBaseDraft>['definition'];

const guardrailDraft = z.object({
  definition: z.strictObject({
    name: z.string().min(1).max(255), description: z.string().max(1024).optional(),
    stage: z.enum(['prompt', 'response']), execution_mode: z.enum(['blocking', 'background']),
    policy: z.string().min(1).max(8000), model: z.string().min(1), replacement_message: z.string().min(1).max(2000),
    cadence: z.enum(['every_turn', 'first_message']).default('every_turn'),
    check_every_n_messages: z.number().int().min(1).max(10000).default(1),
    on_violation: z.enum(['correct', 'replace']).default('correct'),
  }),
});
export type GuardrailDefinition = z.infer<typeof guardrailDraft>['definition'];

const dictionary = z.object({
  summary: z.string().trim().min(1),
  rows: z.array(z.object({ name: z.string().min(1), kind: z.string().min(1), definition: z.string() }).transform(({ name, kind, definition }) => ({ name, value: kind, detail: definition }))),
});
const brief = z.object({
  title: z.string().optional(),
  summary: z.string().trim().min(1),
  rows: z.array(z.object({ signal: z.string().min(1), value: z.union([z.string(), z.number()]), source: z.string(), source_url: z.string().optional() })
    .transform(({ signal, value, source, source_url }) => ({ name: signal, value: String(value), detail: source, sourceUrl: source_url }))),
});
const workItemDraft = z.object({
  subject: z.string().min(1), details: z.string(), assignees: z.string().default(''), priority: z.enum(['', 'high', 'medium', 'low']).default(''),
  dueDate: z.union([z.iso.date(), z.literal('')]).default(''), relatedRecord: z.string().default(''),
});
const recommendation = z.object({ action: z.string().min(1), reason: z.string().min(1) });
const recommendations = z.object({ rows: z.array(recommendation) });

export function sharedArtifactRenderers(repository: ChatRepository) {
  const loadBrandFonts = inject(brandFontKey, undefined);
  const drafts = new Map<string, PendingEmail>();
  return {
    code_execution_result: ({ artifact, headerStatus }) => h(CodeExecutionResult, { run: codeExecutionResult.parse(artifact.content), headerStatus }),
    deck: ({ artifact, headerActions, resolveFigure }) => h(PresentationDeck, { loadBrandFonts, key: artifact.id, headerActions, resolveFigure, value: deck.parse(artifact.content) }),
    work_item_draft: ({ artifact, headerStatus, saveWorkItemDraft, signal }) => h(WorkItemDraft, { draft: workItemDraft.parse(artifact.content), headerStatus, saveWorkItemDraft, signal }),
    draft_tool: ({ artifact, headerStatus }) => h(ToolPreview, { headerStatus, draft: toolDraft.parse(artifact.content), state: artifact.artifactState }),
    draft_skill: ({ artifact, headerStatus }) => h(SkillPreview, { headerStatus, draft: parseSkillDraft(artifact.content), state: artifact.artifactState, title: artifact.title }),
    draft_email: ({ conversationId, artifact, headerStatus, headerActions, saveEmailDraft, loadFile, signal }) => {
      return h(EmailDraft, {
        drafts, draftKey: JSON.stringify([conversationId, artifact.id]), policy: repository.files?.policy,
        headerStatus, headerActions, saveEmailDraft, loadFile, signal, title: artifact.title,
        sent: artifact.artifactState?.sent === true, draft: emailDraft.parse(artifact.content),
      });
    },
    draft_artifact_renderer: ({artifact,headerStatus,headerActions,reviewRendererDraft,signal}) => h(RendererDraft, {headerStatus,headerActions,reviewRendererDraft,signal,name:artifact.title,content:z.record(z.string(),z.unknown()).parse(artifact.content),state:artifact.artifactState}),
    draft_knowledge_base: ({ artifact, headerStatus, headerActions, reviewResourceDraft, signal }) => h(ResourceDraft, { headerStatus, headerActions, review: reviewResourceDraft, signal, files: repository.files,
          knowledgeBase: knowledgeBaseDraft.parse(artifact.content).definition, title: artifact.title, state: artifact.artifactState }),
    draft_guardrail: ({ artifact, headerStatus, headerActions, reviewResourceDraft, signal }) => h(ResourceDraft, { headerStatus, headerActions, review: reviewResourceDraft, signal, guardrail: guardrailDraft.parse(artifact.content).definition, title: artifact.title, state: artifact.artifactState }),
    draft_agent: ({ artifact, headerStatus, headerActions, reviewResourceDraft, signal }) => h(ResourceDraft, { headerStatus, headerActions, review: reviewResourceDraft, signal, agent: agentDraft.parse(artifact.content).definition, title: artifact.title, state: artifact.artifactState }),
    data_dictionary: ({ artifact }) => h(AcornReferenceTable, { variant: 'fields', ...dictionary.parse(artifact.content) }),
    entity_brief: ({ artifact }) => h(AcornReferenceTable, { variant: 'evidence', ...brief.parse(artifact.content) }),
    invitation_draft: ({ artifact, saveInvitationDraft, signal }) => h(InvitationDraft, { draft: invitation.parse(artifact.content), saveInvitationDraft, signal }),
    action_list: ({ artifact }) => h(Recommendations, recommendations.parse(artifact.content)),
  } satisfies ChatArtifactRenderers;
}
