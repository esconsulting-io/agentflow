import {listKnowledgeBaseSourcesApiV1KnowledgeBasesKnowledgeBaseIdSourcesGet,type KnowledgeBaseSourcesResponse as KnowledgeBaseSourcePage} from '@es-agentflow/sdk';
import type {coreSession} from './core-session.ts';
const generation=/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const sourceStates=new Set(['uploaded','queued','processing','indexed','empty','failed','removed']);
const count=(value:unknown)=>typeof value==='number'&&Number.isSafeInteger(value)&&value>=0;
const identifier=(value:unknown)=>typeof value==='string'&&value.length>0&&value.length<=255&&value===value.trim();
const timestamp=(value:unknown)=>typeof value==='string'&&/^\d{4}-\d{2}-\d{2}T.*(?:Z|[+-]\d{2}:\d{2})$/.test(value)&&Number.isFinite(Date.parse(value));
function validInventory(page:KnowledgeBaseSourcePage) {
 return Array.isArray(page.sources)&&typeof page.has_more==='boolean'&&count(page.total_count)&&count(page.processing_count)&&
  (page.next_cursor===null||identifier(page.next_cursor))&&page.sources.every(source=>
   source&&identifier(source.document_id)&&generation.test(source.generation)&&
   (source.original_filename===null||typeof source.original_filename==='string')&&
   (source.media_type===null||typeof source.media_type==='string')&&
   (source.size_bytes===null||count(source.size_bytes))&&sourceStates.has(source.state)&&
   (source.published_generation===null||generation.test(source.published_generation))&&
   count(source.chunk_count)&&timestamp(source.created_at)&&timestamp(source.updated_at));
}
export async function readKbSourceInventory(request:ReturnType<typeof coreSession>,id:string):Promise<KnowledgeBaseSourcePage>{
 const sources:KnowledgeBaseSourcePage['sources']=[],ids=new Set<string>(),cursors=new Set<string>();let after:string|undefined,total:number|null=null,processing:number|null=null;
 for(let pageNumber=0;pageNumber<10;pageNumber++){
  const page=(await listKnowledgeBaseSourcesApiV1KnowledgeBasesKnowledgeBaseIdSourcesGet({...request(),path:{knowledge_base_id:id},query:{limit:1000,after}})).data;if(!validInventory(page)||page.kb_id!==id||page.sources.length>1000||total!==null&&page.total_count!==total||processing!==null&&page.processing_count!==processing)throw Error('Retained sources changed while loading. Refresh the file list.');total=page.total_count;processing=page.processing_count;
  for(const source of page.sources){if(ids.has(source.document_id))throw Error('Retained source inventory overlaps. Refresh the file list.');ids.add(source.document_id);sources.push(source);}
  if(!page.has_more){if(page.next_cursor!==null||sources.length!==total||processing>total)throw Error('Retained source inventory is incomplete.');return{kb_id:id,sources,total_count:total,processing_count:processing,has_more:false,next_cursor:null};}
  if(!page.sources.length||!page.next_cursor||page.next_cursor!==page.sources.at(-1)?.document_id||cursors.has(page.next_cursor))throw Error('Retained source cursor could not be verified.');after=page.next_cursor;cursors.add(after);
 }
 throw Error('The source inventory is too large to verify in this view.');
}
