import type { InlineTrend, StructuredContentBlock, StructuredMarkdownData } from '@es-agentflow/acorn-ui-elements';
import { artifactFailure } from './chat-artifact-data.js';
import type { ChatArtifactRef, ChatLayout, ChatTurnItem } from './live-chat.js';

const layouts = ['carousel', 'gallery', 'split'] as const;
const tagPrefixes = ['<artifact-marker', ...layouts.flatMap(name => ['<' + name + '>', '</' + name + '>'])];
const marker = /^<artifact-marker\b(?:[^<>"']|"[^"]*"|'[^']*')*\/>/i;
const unfinishedMarker = /^<artifact-marker\b(?:[^<>"']|"[^"]*"|'[^']*')*(?:"[^"]*|'[^']*)?$/i;

function isEscaped(text: string, index: number): boolean {
  let slashes = 0;
  while (index > 0 && text[--index] === '\\') slashes++;
  return slashes % 2 === 1;
}

function attributes(tag:string):Map<string,string>|null {
  const attributes = new Map<string, string>();
  for (const attribute of tag.matchAll(/([\w:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')/g)) {
    const name = attribute[1]!.toLowerCase();
    if (attributes.has(name)) return null;
    attributes.set(name, attribute[2] ?? attribute[3]!);
  }
  return attributes;
}
function isDraftMarker(tag:string){const value=attributes(tag);return value?.get('type')==='draft_artifact_renderer'&&Boolean(value.get('id')?.trim());}

function projectMarkers(text:string,streaming:boolean,consume:(tag:string,offset:number,start:number)=>boolean):string {
  const tokens = /^(?:(?<quote>(?: {0,3}>)+)[ \t]?)? {0,3}(?<fence>`{3,}|~{3,})[^\n]*(?:\n|$)|(?<ticks>`+)|<artifact-marker\b|<\/?(?:carousel|gallery|split)>/gim;
  let result = '', cursor = 0;
  for (let token = tokens.exec(text); token; token = tokens.exec(text)) {
    const start = token.index;
    result += text.slice(cursor, start);
    let end = tokens.lastIndex;
    const { fence, quote, ticks } = token.groups!;
    if (!fence && isEscaped(text, start)) {
      result += token[0];
    } else if (fence) {
      const quoteDepth = quote?.match(/>/g)?.length ?? 0;
      const prefix = quoteDepth ? `(?: {0,3}>){${quoteDepth}}[ \\t]?` : '';
      const closing = new RegExp(`^${prefix} {0,3}${fence[0]}{${fence.length},}[ \\t]*(?:\\r?\\n|$)`, 'gm');
      closing.lastIndex = end;
      const close = closing.exec(text);
      if (!close) return result + text.slice(start);
      end = close.index + close[0].length;
      result += text.slice(start, end);
    } else if (ticks) {
      const closing = /`+/g;
      closing.lastIndex = end;
      let close = closing.exec(text);
      while (close && close[0].length !== ticks.length) close = closing.exec(text);
      if (close) end = close.index + close[0].length;
      result += text.slice(start, end);
    } else if (token[0].endsWith('>')) {
      if (!consume(token[0], result.length, start)) result += token[0];
    } else {
      const remaining = text.slice(start), tag = marker.exec(remaining)?.[0];
      if (tag) {
        end = start + tag.length;
        if (!consume(tag, result.length, start)) result += tag;
      } else {
        if (streaming && unfinishedMarker.test(remaining)) return result;
        result += token[0];
      }
    }
    cursor = end;
    tokens.lastIndex = end;
  }
  let tail = text.slice(cursor);
  const partial = tail.lastIndexOf('<');
  if (streaming && partial >= 0 && !isEscaped(text, cursor + partial)) {
    const suffix = tail.slice(partial).toLowerCase();
    if (tagPrefixes.some(tag => tag.startsWith(suffix))) tail = tail.slice(0, partial);
  }
  return result + tail;
}
export function artifactAuthoringText(text:string,streaming=false):string{return projectMarkers(text,streaming,isDraftMarker);}

export function assistantResponseBlocks(content: string, streaming: boolean, openConversationReferences = false, inlineTrends?: readonly InlineTrend[]): readonly StructuredContentBlock[] {
  if (!content.trim()) return [];

  if (!/```|~~~/.test(content)) content = content.replace(/^([^\n<>`~]*)$/gm, line =>
    /^(?: {4}|\t)|:\/\/|[[\]]/.test(line) ? line :
      line.replace(/([a-z][.:])(?=(?:Now I['’]ll|Let me|I['’]ll) )/g, '$1 '));
  const data: StructuredMarkdownData = content.includes('<')
    ? { content, webCitations: streaming ? 'streaming' : 'ready', webCitationFavicons: true, ...(inlineTrends && { inlineTrends }), ...(openConversationReferences && { openConversationReferences }) }
    : { content };
  return [{ id: 'response', state: 'ready', content: { type: 'markdown', data } }];
}

export function chatArtifactDefaultTitle(type: string): string {
  if (type === 'draft_artifact_renderer') return 'Artifact draft';
  const name = type.replace(/[_-]+/g, ' ').trim();
  return name ? name[0]!.toUpperCase() + name.slice(1) : 'Artifact';
}

type Anchor = { id: string; offset: number; layout?: ChatLayout };

export function liveChatPresentation(text:string,streaming=false){
 const artifacts=new Map<string,ChatArtifactRef>();
 const anchors: (Anchor & { start: number })[] = [];
 let layout: ChatLayout | undefined;
 const hidden: { start: number; end: number }[] = [];
 let hiddenLength = 0;
 function hide(start: number, tag: string) {
   hidden.push({ start, end: start + tag.length });
   hiddenLength += tag.length;
   return true;
 }
 const prose=projectMarkers(text,streaming,(tag, offset, start)=>{
  if (tag.startsWith('</')) {
    if (!layout || tag.toLowerCase() !== '</' + layout.presentation + '>') return false;
    layout = undefined;
    return hide(start, tag);
  }
  const presentation = layouts.find(name => tag.length === name.length + 2 && tag.toLowerCase() === '<' + name + '>');
  if (presentation) {
    if (layout) return false;
    layout = { start, presentation };
    return hide(start, tag);
  }
  const value=attributes(tag),id=value?.get('id')?.trim(),type=value?.get('type')?.trim();
  if(!id||!type||id.length>200||type.length>120)return false;
  const status=value?.get('stream_status')??'';
  const failureReason=artifactFailure(status);
  const state=failureReason?'error'
   :['in_progress','executing','queued','pending'].includes(status)||streaming&&!status?'partial':'ready';
  const previous = artifacts.get(id);
  if (previous && previous.type !== type) return false;
  if (!previous) anchors.push({ id, offset, start, ...(layout && { layout }) });
  const title = value?.get('title');
  const mode = value?.get('display_mode') ?? previous?.displayMode;
  artifacts.set(id,{id,type,...(mode === 'inline' || mode === 'panel' ? { displayMode: mode } : {}),title:(title !== 'Artifact' && title)||previous?.title||chatArtifactDefaultTitle(type),state,
   ...(failureReason && {failureReason}),
   ...value?.get('has_renderable_payload') === 'true' && {hasRenderablePayload:true}});
  return hide(start, tag);
 });
 const visibleEnd = prose.length + hiddenLength;
 if (visibleEnd < text.length) hidden.push({ start: visibleEnd, end: text.length });
 return{text:prose,artifacts:[...artifacts.values()],anchors,hidden};
}

type ChatContent = ReturnType<typeof liveChatPresentation>;

export function projectChatTurnContent(
  timeline: readonly ChatTurnItem[],
  response: ChatContent,
  streaming: boolean,
  source?: string,
): { timeline: ChatTurnItem[]; artifacts: ChatArtifactRef[] } {
  const raw = timeline.flatMap(item => item.kind === 'text' ? [item.text] : []).join('');
  const streamed = source !== undefined && raw === source ? response : liveChatPresentation(raw, streaming);
  const refs = new Map(response.artifacts.map(ref => [ref.id, ref]));
  const savedTypes = new Map(response.artifacts.map(ref => [ref.id, ref.type]));
  for (const event of streamed.artifacts) {
    const saved = refs.get(event.id);
    const latest = saved?.type === event.type && saved.state !== 'partial' && (event.state === 'partial' || !streaming) ? saved : event;
    const other = latest === event ? saved : event;
    const title = latest.title === chatArtifactDefaultTitle(latest.type) && other?.type === latest.type ? other.title : latest.title;
    refs.set(event.id, { ...latest, title });
  }
  const matches = response.text.startsWith(streamed.text);
  const eventAnchors = new Map(streamed.anchors.map(anchor => [anchor.id, anchor.offset]));
  const savedAnchors = matches ? response.anchors.filter(anchor => {
    const eventOffset = eventAnchors.get(anchor.id);
    return refs.get(anchor.id)?.type === savedTypes.get(anchor.id) &&
      (eventOffset === undefined || anchor.offset < eventOffset);
  }) : [];

  const ordered: ChatTurnItem[] = [];
  const placed = new Set<string>();
  function appendText(text: string) {
    if (!text) return;
    if (/<artifact-marker\b/i.test(text)) {
      for (const { start } of liveChatPresentation(text).hidden.reverse()) {
        text = text.slice(0, start) + '&lt;' + text.slice(start + 1);
      }
    }
    const previous = ordered.at(-1);
    if (previous?.kind === 'text') previous.text += text;
    else ordered.push({ kind: 'text', text });
  }
  function appendSegment(text: string, start: number, end: number, anchors: readonly Anchor[]) {
    let cursor = start;
    for (const anchor of anchors) {
      if (placed.has(anchor.id)) continue;
      placed.add(anchor.id);
      if (anchor.offset > cursor) appendText(text.slice(cursor, anchor.offset));
      const { layout } = anchor;
      ordered.push({ kind: 'artifact', id: anchor.id, ...(layout && { layout }) });
      cursor = anchor.offset;
    }
    if (cursor < end) appendText(text.slice(cursor, end));
  }
  let rawOffset = 0, textOffset = 0, removed = 0, hiddenIndex = 0, anchorIndex = 0;
  for (const [index, item] of timeline.entries()) {
    if (item.kind !== 'text') {
      if (item.kind !== 'artifact' || !placed.has(item.id)) ordered.push({ ...item });
      if (item.kind === 'artifact') placed.add(item.id);
      continue;
    }
    rawOffset += item.text.length;
    const anchors: Anchor[] = [];
    while (streamed.anchors[anchorIndex] && streamed.anchors[anchorIndex]!.start < rawOffset) {
      anchors.push(streamed.anchors[anchorIndex++]!);
    }
    while (streamed.hidden[hiddenIndex] && streamed.hidden[hiddenIndex]!.end <= rawOffset) {
      const range = streamed.hidden[hiddenIndex++]!;
      removed += range.end - range.start;
    }
    const nextHidden = streamed.hidden[hiddenIndex];
    const partial = nextHidden ? Math.max(0, rawOffset - nextHidden.start) : 0;
    const end = rawOffset - removed - partial;
    anchors.push(...savedAnchors.filter(anchor =>
      (anchor.offset > textOffset || index === 0 && anchor.offset === textOffset) &&
      anchor.offset <= end,
    ));
    appendSegment(streamed.text, textOffset, end, anchors.sort((left, right) => left.offset - right.offset));
    textOffset = end;
  }
  if (!raw) {
    appendSegment(response.text, 0, response.text.length, response.anchors);
  } else if (matches && response.text.length > textOffset) {
    const anchors = savedAnchors.filter(anchor => anchor.offset > textOffset ||
      anchor.offset === textOffset && timeline.at(-1)?.kind === 'text');
    appendSegment(response.text, textOffset, response.text.length, anchors);
  }
  return { timeline: ordered, artifacts: [...refs.values()] };
}
