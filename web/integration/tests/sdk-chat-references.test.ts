import type { ConversationReference } from '@es-agentflow/acorn-ui-elements';
import { createClient } from '@es-agentflow/sdk';
import { expect, test } from 'vitest';
import { readChatReference } from '../src/lib/sdk-chat-references.js';

const reference = (type: string, attributes: ConversationReference['attributes'], kind: ConversationReference['kind'] = 'citation'): ConversationReference => ({
  id: 'reference', label: 'Reference', kind, type, attributes,
});
const signal = () => new AbortController().signal;

function replies(...responses: unknown[]) {
  const calls: {url: URL; body: unknown; signal: AbortSignal}[] = [];
  const sdk = createClient({baseUrl:'https://example.test',fetch:async (input,init)=>{
    const request = new Request(input,init);
    calls.push({url:new URL(request.url),body:request.body ? await request.json() : undefined,signal:request.signal});
    if (!responses.length) throw Error('Unexpected request');
    return Response.json(responses.shift());
  }});
  return {sdk,calls};
}

test('reads the exact compound knowledge base chunk locator', async () => {
  const {sdk,calls}=replies({content:'Lease amendment'});
  await expect(readChatReference(sdk,reference('kb',{id:'kb:kb:document:0:0'}),signal()))
    .resolves.toEqual({title:'Reference',content:'Lease amendment'});
  expect(decodeURIComponent(calls[0]!.url.pathname)).toBe('/api/v1/knowledge-bases/kb/chunks/kb:document:0');
});

test('finds a legacy fileless chunk only when its index identifies a single source', async () => {
  const {sdk,calls}=replies(
    {page:1,has_next:true,chunks:[{chunk_index:2,content:'Lease amendment'}]},
    {page:2,has_next:false,chunks:[{chunk_index:3,content:'Another page'}]},
    {page:1,has_next:false,chunks:[{chunk_index:2,content:'First file'},{chunk_index:2,content:'Another file'}]},
  );
  const legacy=reference('kb',{id:'kb',chunk_index:'2'});
  await expect(readChatReference(sdk,legacy,signal())).resolves.toMatchObject({content:'Lease amendment'});
  expect(calls[1]!.url.pathname).toBe('/api/v1/knowledge-bases/kb/content');
  expect(Object.fromEntries(calls[1]!.url.searchParams)).toEqual({page:'2',page_size:'100'});
  await expect(readChatReference(sdk,legacy,signal())).rejects.toThrow('more than one source');
});

test('opens the cited wiki revision only when the returned path matches', async () => {
  const file='notes/plan.md',url='wiki://notes%2Fplan.md/2026-11-29T00:00:00.000000/'+'a'.repeat(64);
  const {sdk,calls}=replies({path:file,content:'Cited plan'},{path:'notes/another.md',content:'Another page'});
  const wiki=reference('wiki',{url,file});
  await expect(readChatReference(sdk,wiki,signal())).resolves.toMatchObject({content:'Cited plan'});
  expect(calls[0]!.url.pathname).toBe('/api/v1/wiki/citation');
  expect(calls[0]!.url.searchParams.get('source')).toBe(url);
  await expect(readChatReference(sdk,wiki,signal())).rejects.toThrow('revision is unavailable');
});

test('requests the exact cited revision and rejects mismatches', async () => {
  const revision={text_sha256:'a'.repeat(64),start_line:3,end_line:4};
  const {sdk,calls}=replies({...revision,content:'Cited lines'},{...revision,end_line:5,content:'Incorrect lines'});
  const passage=reference('kb_document',{url:'kb://portfolio/lease',text_sha256:revision.text_sha256,start_line:'3',end_line:'4'});
  const controller=new AbortController();
  await expect(readChatReference(sdk,passage,controller.signal)).resolves.toMatchObject({content:'Cited lines'});
  controller.abort();
  expect(calls[0]!.signal.aborted).toBe(true);
  expect(Object.fromEntries(calls[0]!.url.searchParams)).toEqual({kb_id:'portfolio',document_id:'lease',start_line:'3',end_line:'4',text_sha256:revision.text_sha256});
  await expect(readChatReference(sdk,passage,signal())).rejects.toThrow('revision is unavailable');
  expect(calls.map(call=>call.url.pathname)).toEqual(Array(2).fill('/api/v1/documents/citation-text'));
});

test('opens authorized text file mentions as documents without trusting the displayed label',async()=>{
  const {sdk,calls}=replies({results:[{type:'file',id:'f1',status:'resolved',name:'tips.txt'}]},
    {encoding:'utf-8',content:'First tip\nSecond tip'});
  const result=await readChatReference(sdk,reference('file',{id:'f1',file_id:'other'},'mention'),signal());
  expect(result).toEqual({title:'tips.txt',content:'First tip\nSecond tip'});
  expect(calls[1]!.url.searchParams.get('file_id')).toBe('f1');
});

test('requires an exact, authorized mention before reading record details', async () => {
  const ref={type:'contact',id:'003'};
  const {sdk,calls}=replies({results:[{...ref,id:'another',status:'resolved'}]},
    {results:[{...ref,status:'resolved',name:'Dana Chen'}]}, {fields:[{label:'Account',value:'Harborpoint'}]});
  const mention=reference('contact',{id:ref.id},'mention');
  await expect(readChatReference(sdk,mention,signal())).rejects.toThrow('mentioned record is unavailable');
  expect(calls.map(call=>call.url.pathname)).toEqual(['/api/v1/mentions/resolve']);
  await expect(readChatReference(sdk,mention,signal())).resolves.toEqual({title:'Dana Chen',content:'Account: Harborpoint'});
  expect(calls.map(call=>call.body)).toEqual([{refs:[ref]},{refs:[ref]},ref]);
  expect(calls[2]!.url.pathname).toBe('/api/v1/mentions/hover');
});
