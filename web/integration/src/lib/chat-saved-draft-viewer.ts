import {
  createArtifactRendererDraftSession, createSkillDraftSession, createToolDraftSession,
  type ArtifactRendererDraft, type ToolDraftJson,
} from '@es-agentflow/acorn-ui-core';
import { mountArtifactRendererDraftWorkflow, mountArtifactRendererPreview, registerBadge, mountSkillDraftWorkflow, mountToolDraftWorkflow } from '@es-agentflow/acorn-ui-elements';
import { artifactRecord, artifactText } from './chat-artifact-data.js';
import { toolDraftForm } from './tool-draft-form.js';
import type { ChatArtifact } from './live-chat.js';

const strings = (value: unknown) => Array.isArray(value) ? value.filter((item): item is string => typeof item === 'string') : [];
const readOnly = async () => { throw Error('Open an authoring workflow to make changes.'); };

export function mountSavedDraft(
  body: HTMLElement, source: ChatArtifact, onClose: () => void, headerStatus?: HTMLElement,
) {
  const content = artifactRecord(source.content), state = source.artifactState ?? {};
  const artifactId = source.id;
  const actions = body.ownerDocument.createElement('div');
  if (source.type === 'draft_skill') {
    const resourceId = artifactText(state.skill_id) ?? null;
    const status = state.discarded === true ? 'discarded' : state.created === true || resourceId ? 'created' : 'draft';
    const rawTools = content.required_tools ?? content.requiredTools;
    const requiredTools = Array.isArray(rawTools) ? rawTools.flatMap(value => {
      const row = artifactRecord(value);
      const id = (typeof value === 'string' ? value : artifactText(row.id ?? row.name))?.trim();
      return id ? [{ id, label: artifactText(row.label ?? row.name) || id }] : [];
    }) : [];
    const files = Object.fromEntries(Object.entries(artifactRecord(content.files)).filter((entry): entry is [string, string] =>
      typeof entry[1] === 'string' && Boolean(entry[0].trim())));
    const session = createSkillDraftSession({ artifactId, canEdit: false, canCreate: false, canDiscard: false }, {
      status, draft: {
        name: artifactText(content.name) ?? '', description: artifactText(content.description) ?? '',
        body: artifactText(content.body) ?? '', tags: strings(content.tags), requiredTools, files,
      },
      receipt: status === 'created' ? { resourceId, createdRecorded: true, assignment: 'needed', assignmentRecorded: false } : undefined,
    }, { save: readOnly, create: readOnly, discard: readOnly, record: readOnly });
    const view = mountSkillDraftWorkflow(body, { session, actionsContainer: actions, onClose });
    return () => { view.dispose(); session.dispose(); };
  }
  if (source.type === 'draft_tool') {
    const draft = toolDraftForm({content});
    const resourceId = artifactText(state.tool_id) ?? null;
    const created = state.created === true || Boolean(resourceId);
    const session = createToolDraftSession({ artifactId, canEdit: false, canRegister: false }, {
      status: created ? 'created' : 'draft',
      draft: {
        name: draft.name, description: draft.description, functionCode: draft.code, requireApproval: draft.approval,
        argsSchema: JSON.parse(draft.schema) as ToolDraftJson, tags: draft.tags.split(',').map(tag => tag.trim()).filter(Boolean),
        group: draft.group || null, sandboxMode: 'deno', exportName: draft.exportName,
      },
      receipt: created ? { resourceId, recorded: true, assignment: 'needed' } : undefined,
    }, { save: readOnly, register: readOnly, record: readOnly });
    const view = mountToolDraftWorkflow(body, { session, actionsContainer: actions, onClose });
    return () => { view.dispose(); session.dispose(); };
  }
  const mdx = artifactText(artifactRecord(content.mdx).source ?? content.mdx_source);
  const example = JSON.stringify(artifactRecord(content.example_data ?? content.example_content), null, 2);
  const legacy = content.render_spec;
  const draft: ArtifactRendererDraft | null = mdx
    ? { kind: 'a2mdx', definition: mdx, example }
    : legacy && Object.keys(artifactRecord(legacy)).length ? { kind: 'legacy', definition: JSON.stringify(legacy, null, 2), example } : null;
  const resourceId = artifactText(state.saved_artifact_id ?? artifactRecord(content.metadata).saved_artifact_id) ?? null;
  const saved = state.saved === true || Boolean(resourceId);
  if (draft && !saved && headerStatus) {
    registerBadge();
    const badge = body.ownerDocument.createElement('acorn-badge');
    badge.setAttribute('size', 'sm');
    badge.textContent = 'Draft';
    const preview = mountArtifactRendererPreview(body, draft);
    headerStatus.append(badge);
    return () => { badge.remove(); preview.dispose(); };
  }
  const session = createArtifactRendererDraftSession({ artifactId, canEdit: false, canSave: false }, {
    draft, status: saved ? 'saved' : 'draft',
    receipt: saved ? { resourceId, recorded: true, assignment: 'needed' } : undefined,
  }, { save: readOnly, finalize: readOnly, record: readOnly });
  const view = mountArtifactRendererDraftWorkflow(body, { session, actionsContainer: actions, onClose });
  return () => { view.dispose(); session.dispose(); };
}
