import type { PlanContent, PlanStep, SavedDatasetArtifactKind } from '@es-agentflow/acorn-ui-elements';

const chatDatasetKinds = [
  'line_chart', 'bar_chart', 'donut_chart', 'scatter_chart', 'bubble_chart', 'heatmap_chart',
  'waterfall_chart', 'beeswarm_chart', 'table', 'metric',
] as const satisfies readonly SavedDatasetArtifactKind[];

type ChatDatasetKind = typeof chatDatasetKinds[number];
const datasetKinds: ReadonlySet<string> = new Set(chatDatasetKinds);

export function isChatDatasetKind(type: string): type is ChatDatasetKind {
  return datasetKinds.has(type);
}

const inlineMediaKinds = ['magazine', 'html_canvas', 'motion_html_canvas', 'podcast_episode'] as const;
export type InlineChatMediaKind = typeof inlineMediaKinds[number];
const inlineMediaTypes: ReadonlySet<string> = new Set(inlineMediaKinds);

export function isInlineChatMedia(type: string): type is InlineChatMediaKind {
  return inlineMediaTypes.has(type);
}

export const preparedChatArtifactTypes: ReadonlySet<string> = new Set([
  'chart', 'sparkline', 'timeline', 'quiz', 'kpi_card', 'word_cloud', 'youtube_video',
  'generated_image', 'meetings', 'saved_file', 'spreadsheet',
  'draft_skill', 'draft_tool', 'draft_artifact_renderer',
]);

export const nativeChatArtifactTypes: ReadonlySet<string> = new Set([
  'draft_plan', 'draft_task', 'draft_linear_issue', 'tasks_table', 'automation',
  'python_execution_result', 'runtime_result', 'model_council', 'model_election',
  ...inlineMediaKinds, 'map', 'email_thread', 'message_history',
  ...chatDatasetKinds,
  ...preparedChatArtifactTypes,
]);

export function artifactRecord(value: unknown): Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, unknown> : {};
}

export const artifactText = (value: unknown) => typeof value === 'string' ? value : undefined;
export const artifactRows = (value: unknown) => Array.isArray(value) ? value.map(artifactRecord) : [];
export const positiveInteger = (value: unknown) =>
  typeof value === 'number' && Number.isSafeInteger(value) && value > 0 ? value : undefined;

export function artifactFailure(status: unknown) {
  if (status === 'cancelled' || status === 'canceled') return 'cancelled';
  if (status === 'error' || status === 'failed') return 'failed';
  return undefined;
}

export function planProgress(steps: PlanContent['steps']) {
  return steps.length ? { completed: steps.filter(step => step.status === 'completed').length, total: steps.length } : undefined;
}

export function readArtifactPlan(value: unknown): PlanContent {
  const content = artifactRecord(value);
  const seen = new Set<string>();
  const steps: PlanStep[] = [];
  for (const row of artifactRows(content.steps)) {
    const id = artifactText(row.id);
    const text = artifactText(row.content);
    if (!id?.trim() || !text?.trim() || seen.has(id)) continue;
    const status = row.status === 'completed' ? 'completed'
      : row.status === 'in_progress' || row.status === 'in-progress' ? 'in-progress' : 'pending';
    seen.add(id);
    steps.push({ id, content: text, status });
  }
  return { version: positiveInteger(content.version) ?? 1, steps };
}

export function podcastAsset(content: Record<string, unknown>) {
  const id = artifactText(content.audio_file_id);
  return id?.trim() ? { id, filename: artifactText(content.audio_filename)?.trim() || 'podcast.mp3' } : undefined;
}

export function savedArtifactFile(type: string, content: Record<string, unknown>) {
  const image = type === 'generated_image';
  const id = artifactText(image ? content.image_file_id : content.file_id);
  if (!id?.trim()) return undefined;
  const name = artifactText(image ? content.filename : content.name)?.trim() || (image ? 'image.png' : 'File');
  const mime = artifactText(content.content_type)?.toLowerCase().split(';')[0]?.trim();
  const extension = name.split('.').at(-1)?.toLowerCase() ?? '';
  const knownTypes: Readonly<Record<string, string>> = {
    png: 'image/png', jpg: 'image/jpeg', jpeg: 'image/jpeg', webp: 'image/webp', gif: 'image/gif', svg: 'image/svg+xml', heic: 'image/heic',
    pdf: 'application/pdf', txt: 'text/plain', md: 'text/markdown', csv: 'text/csv', json: 'application/json',
  };
  return { id, name, mime: mime || knownTypes[extension] || 'application/octet-stream' };
}

export function artifactLoadingShape(type: string) {
  if (type === 'metric' || type === 'kpi_card') return 'kpi';
  if (type === 'deck' || type === 'map' || type === 'sparkline') return type;
  if (type === 'chart' || type === 'word_cloud' || (isChatDatasetKind(type) && type !== 'table')) return 'chart';
  switch (type) {
    case 'table': case 'spreadsheet': case 'data_dictionary': case 'change_results': case 'entity_brief':
    case 'tasks_table': case 'records_table': case 'warehouse_query_result': return 'table';
    case 'podcast_episode': return 'audio';
    case 'meetings': return 'meetings';
    case 'meeting_agenda': case 'action_list': case 'email_thread': case 'message_history': case 'news_digest':
    case 'work_board': case 'record_list': case 'timeline': case 'quiz': return 'list';
    case 'draft_email': case 'draft_skill': case 'draft_agent': case 'draft_artifact_renderer':
    case 'draft_guardrail': case 'draft_knowledge_base': case 'draft_tool': case 'invitation_draft':
    case 'message_draft': case 'work_item_draft': case 'record_review': case 'report':
    case 'automation_outline': case 'vote_summary': return 'document';
  }
}
