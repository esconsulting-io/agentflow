import { type createClient,
  getChunkDetailsApiV1KnowledgeBasesKnowledgeBaseIdChunksChunkIdGet,
  browseKbContentApiV1KnowledgeBasesKnowledgeBaseIdContentGet,
  getAttachmentCitationTextApiV1DocumentsAttachmentCitationTextGet,
  getDocumentCitationTextApiV1DocumentsCitationTextGet,
  getDocumentViewerApiV1DocumentsViewerGet,
  readWikiCitationEndpointApiV1WikiCitationGet,
  resolveMentionsApiV1MentionsResolvePost,
  mentionHoverApiV1MentionsHoverPost
} from '@es-agentflow/sdk';
type CoreClient = ReturnType<typeof createClient>;
import type { ConversationReference } from '@es-agentflow/acorn-ui-elements';

function sourceText(content: unknown): string {
  if (typeof content !== 'string' || !content.trim()) throw new Error('The cited source is unavailable.');
  return content;
}

function integer(value: string | undefined, minimum: number): number | undefined {
  if (!value || !/^\d+$/.test(value)) return;
  const number = Number(value);
  if (Number.isSafeInteger(number) && number >= minimum) return number;
}

async function readChunk(sdk: CoreClient, attributes: ConversationReference['attributes'], signal: AbortSignal): Promise<string> {
  const [kb, ...parts] = (attributes.id ?? '').split(':');
  if (!kb || !/^[\w-]+$/.test(kb)) throw new Error('Invalid knowledge base reference.');
  const locatorIndex = integer(parts.at(-1), 0);
  const chunkId = locatorIndex === undefined ? '' : parts.slice(0, -1).join(':');
  if (chunkId) {
    try {
      const chunk = (await getChunkDetailsApiV1KnowledgeBasesKnowledgeBaseIdChunksChunkIdGet({ client:sdk, signal, throwOnError:true, path:{knowledge_base_id:kb, chunk_id:chunkId} })).data;
      signal.throwIfAborted();
      return sourceText(chunk.content);
    } catch (error) {
      if (parts.length !== 2 || !(error instanceof Error && 'status_code' in error && error.status_code === 404)) throw error;
    }
  } else if (parts.length) {
    throw new Error('Invalid knowledge base chunk reference.');
  }
  const file = attributes.file || attributes.filename || attributes.source_file;
  const index = integer(attributes.chunk_index, 0) ?? locatorIndex;
  if (!file && index === undefined) throw new Error('The cited chunk location is missing.');
  let match: string | undefined;
  for (let page = 1; ; page++) {
    signal.throwIfAborted();
    const results = (await browseKbContentApiV1KnowledgeBasesKnowledgeBaseIdContentGet({ client:sdk, signal, throwOnError:true, path:{knowledge_base_id:kb},query:{page,page_size:100,source_file:file||undefined} })).data;
    signal.throwIfAborted();
    if (results.page !== page) break;
    for (const chunk of results.chunks) {
      if (index !== undefined && chunk.chunk_index !== index) continue;
      if (file) return sourceText(chunk.content);
      if (match !== undefined) throw new Error('The cited chunk matches more than one source.');
      match = sourceText(chunk.content);
    }
    if (!results.has_next && match !== undefined) return match;
    if (!results.has_next) break;
  }
  throw new Error('The cited knowledge base chunk is unavailable.');
}

async function readDocument(sdk: CoreClient, reference: ConversationReference, signal: AbortSignal): Promise<string> {
  const attrs = reference.attributes;
  const start = integer(attrs.start_line, 1);
  const end = integer(attrs.end_line, 1);
  const hash = attrs.text_sha256;
  const hasRange = attrs.start_line !== undefined || attrs.end_line !== undefined || hash !== undefined;
  if ((hasRange && (start === undefined || end === undefined || start > end)) || (hash !== undefined && !/^[0-9a-f]{64}$/.test(hash))) {
    throw new Error('Invalid cited document revision or line range.');
  }
  const attachment = reference.type === 'file';
  const locator = !attachment && /^kb:\/\/([^/]+)\/([^/?#]+)$/.exec(attrs.url ?? '');
  const kb = locator ? decodeURIComponent(locator[1]!) : '';
  const document = locator ? decodeURIComponent(locator[2]!) : '';
  const file = attrs.id || attrs.file_id || '';
  if (attachment ? !file : !/^[\w-]+$/.test(kb) || !document || /[\s/?#]/.test(document)) {
    throw new Error('Invalid cited document source.');
  }
  if (hash) {
    const range={text_sha256:hash,start_line:start!,end_line:end!};
    const page=attachment
      ?(await getAttachmentCitationTextApiV1DocumentsAttachmentCitationTextGet({ client:sdk, signal, throwOnError:true, query:{file_id:file,...range} })).data
      :(await getDocumentCitationTextApiV1DocumentsCitationTextGet({ client:sdk, signal, throwOnError:true, query:{kb_id:kb,document_id:document,...range} })).data;
    signal.throwIfAborted();
    if (page.text_sha256 !== hash || page.start_line !== start || page.end_line !== end) {
      throw new Error('The cited document revision is unavailable.');
    }
    return sourceText(page.content);
  }
  const result = (await getDocumentViewerApiV1DocumentsViewerGet({ client:sdk, signal, throwOnError:true, query:attachment?{source:'attachment',file_id:file}:{source:'knowledge_base',kb_id:kb,document_id:document} })).data;
  signal.throwIfAborted();
  if (result.encoding === 'binary') throw new Error('The cited document passage is unavailable.');
  if (start === undefined || end === undefined) return sourceText(result.content);
  const lines = result.content.split(/\r?\n/);
  if (end > lines.length) throw new Error('The cited document passage is unavailable.');
  return sourceText(lines.slice(start - 1, end).join('\n'));
}

async function readWikiCitation(sdk: CoreClient, attrs: ConversationReference['attributes'], signal: AbortSignal): Promise<string> {
  const locator = /^wiki:\/\/([^/]+)\/[^/?#]+\/[a-f0-9]{64}$/.exec(attrs.url ?? '');
  if (!locator || !attrs.file || decodeURIComponent(locator[1]!) !== attrs.file) {
    throw new Error('Invalid wiki citation source.');
  }
  const page = (await readWikiCitationEndpointApiV1WikiCitationGet({ client:sdk, signal, throwOnError:true, query:{source:attrs.url!} })).data;
  signal.throwIfAborted();
  if (page.path !== attrs.file) throw new Error('The cited wiki revision is unavailable.');
  return sourceText(page.content);
}

function mentionTarget(reference: ConversationReference) {
  const attrs = reference.attributes;
  const id = attrs.id || attrs.record_id || attrs.uuid || attrs.file_id || attrs.meeting_uuid || attrs.sf_id;
  if (id && id.length <= 256 && reference.type && reference.type.length <= 128) return { type: reference.type, id };
}

export async function resolveChatMentions(sdk: CoreClient, references: readonly ConversationReference[], signal: AbortSignal) {
  const requested = new Map<string, { type: string; id: string }>();
  for (const reference of references) {
    const target = mentionTarget(reference);
    if (target) requested.set(reference.id, target);
  }
  if (!requested.size) return new Map<string, string>();
  if(requested.size>100)throw new RangeError('At most 100 mentions can be resolved at once.');
  const {results}=(await resolveMentionsApiV1MentionsResolvePost({ client:sdk, signal, throwOnError:true, body:{refs:[...requested.values()]} })).data;
  signal.throwIfAborted();
  const labels = new Map<string, string>();
  for (const [id, target] of requested) {
    const resolved = results.find(result => result.id === target.id && result.type === target.type);
    if (resolved?.status === 'resolved') labels.set(id, resolved.name?.trim() || 'Mentioned record');
  }
  return labels;
}

export async function readChatReference(sdk: CoreClient, reference: ConversationReference, signal: AbortSignal) {
  signal.throwIfAborted();
  if (reference.kind === 'citation') {
    const content = reference.type === 'kb'
      ? await readChunk(sdk, reference.attributes, signal)
      : reference.type === 'wiki'
        ? await readWikiCitation(sdk, reference.attributes, signal)
        : await readDocument(sdk, reference, signal);
    return { title: reference.label, content };
  }

  const ref = mentionTarget(reference);
  if (!ref) throw new Error('Invalid mention reference.');
  const title = (await resolveChatMentions(sdk, [reference], signal)).get(reference.id);
  if (!title) throw new Error('The mentioned record is unavailable.');
  if (ref.type === 'file' && /\.(?:txt|csv|tsv|md|json|log)$/i.test(title)) {
    const content = await readDocument(sdk, { ...reference, attributes: { id: ref.id } }, signal);
    return { title, content };
  }
  const hover = (await mentionHoverApiV1MentionsHoverPost({ client:sdk, signal, throwOnError:true, body:ref })).data;
  signal.throwIfAborted();
  if(!Array.isArray(hover.fields))throw Error('Mention details are unavailable.');
  const details = hover.fields.filter(field => field.label.trim() && field.value.trim());
  return { title, content: details.map(field => field.label + ': ' + field.value).join('\n') || title };
}
