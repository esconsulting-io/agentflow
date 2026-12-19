import { retryRead } from './read-recovery.ts';
import {computed,ref,shallowRef} from 'vue';
import type {KbSearchRequest} from '@es-agentflow/sdk';
import type { KBChunk, KBSearchResponse } from "./responses/knowledge-bases.ts";
import type {KnowledgeBasesRepository} from './knowledge-bases.ts';
export interface KnowledgeBaseSearchOptions {searchType:'semantic'|'keyword'|'hybrid';topK:number|undefined;threshold:number|undefined;alpha:number|undefined;rrfK:number|undefined;neighbors:number|undefined;surrounding:boolean;fieldWeighting:boolean;rerank:boolean}
export type KnowledgeBaseSearchRequest=KbSearchRequest;
export interface KnowledgeBaseSearchSnapshot {requestId:number;payload:KnowledgeBaseSearchRequest;summary:string}
export function defaultKnowledgeBaseSearchOptions():KnowledgeBaseSearchOptions{return{searchType:'hybrid',topK:5,threshold:.1,alpha:.5,rrfK:60,neighbors:2,surrounding:false,fieldWeighting:false,rerank:false};}
export function knowledgeBaseSearchNumber(raw:string,previous:number|undefined,badInput=false):number|undefined{if(badInput)return previous;if(!raw.trim())return undefined;const value=Number(raw);return Number.isFinite(value)?value:previous;}
export function knowledgeBaseSearchRequest(query:string,options:KnowledgeBaseSearchOptions):KnowledgeBaseSearchRequest{return{query,search_type:options.searchType,limit:options.topK,similarity_threshold:options.threshold,alpha:options.alpha,rrf_k:options.rrfK,enable_surrounding_chunks:options.surrounding,neighboring_chunks_count:options.neighbors,rerank:options.rerank};}
export function knowledgeBaseSearchCustom(options:KnowledgeBaseSearchOptions):boolean{return options.alpha!==.5||options.rrfK!==60||options.neighbors!==2||options.surrounding||options.fieldWeighting||options.rerank;}
export function knowledgeBaseSearchSummary(options:KnowledgeBaseSearchOptions):string{
 const number=(value:number|undefined)=>value===undefined?'server default':String(value);
 return[options.searchType[0]!.toUpperCase()+options.searchType.slice(1),`Max results ${number(options.topK)}`,`Threshold ${number(options.threshold)}`,`Alpha ${number(options.alpha)}`,`RRF k ${number(options.rrfK)}`,`Surrounding ${options.surrounding?'on':'off'}`,`Neighbors ${number(options.neighbors)}`,`Reranking ${options.rerank?'on':'off'}`].join(' · ');
}
export function knowledgeBaseSearchIssue(response:KBSearchResponse):string|null{
 const errors=response.search_metadata.errors??[];
 if(errors.length)return'Retrieval incomplete. '+errors.map(error=>`${error.kb_name}: ${error.message} (${error.error})`).join(' ');

 return null;
}
export function knowledgeBaseSearchScore(score:number|null,kind:KBChunk['score_kind']):string{
 if(score===null||!Number.isFinite(score))return'n/a';
 if(!kind)return`${Math.round(score*100)}%`;
 const label=kind==='cosine_similarity'?'Cosine similarity':kind==='bm25'?'BM25':'RRF';return`${label} ${new Intl.NumberFormat('en-US',{maximumFractionDigits:6}).format(score)}`;
}
export function knowledgeBaseSearchGroups(response:KBSearchResponse){
 const rows=response.documents.map((chunk,index)=>({id:JSON.stringify([chunk.id,index]),title:typeof chunk.metadata.title==='string'&&chunk.metadata.title.trim()?chunk.metadata.title:`Result ${index+1}`,source:chunk.source_file??'',content:chunk.content.length>240?chunk.content.slice(0,239).trimEnd()+'…':chunk.content,score:knowledgeBaseSearchScore(chunk.score,chunk.score_kind??response.search_metadata.score_kind),metrics:[chunk.semantic_score===null?null:`Cosine similarity ${chunk.semantic_score}`,chunk.bm25_score===null?null:`BM25 ${chunk.bm25_score}`,chunk.rrf_score===null?null:`RRF ${chunk.rrf_score}`].filter((value):value is string=>value!==null)}));
 const keys=new Set(rows.map(row=>row.source));if(keys.size<=1)return[{name:'Results',rows}];
 const groups=new Map<string,typeof rows>();for(const row of rows){const name=row.source||'Unknown source';const group=groups.get(name)??[];group.push(row);groups.set(name,group);}return[...groups].map(([name,rows])=>({name,rows}));
}
export function createKnowledgeBaseSearch(){
 const query=ref(''),options=shallowRef(defaultKnowledgeBaseSearchOptions()),phase=ref<'idle'|'loading'|'ready'|'error'|'incomplete'>('idle'),hasSearched=ref(false),error=ref<string|null>(null),response=shallowRef<KBSearchResponse|null>(null),submitted=shallowRef<KnowledgeBaseSearchSnapshot|null>(null),attempted=shallowRef<KnowledgeBaseSearchSnapshot|null>(null);
 let request:AbortController|null=null,serial=0;
 let restoreRun:(()=>void)|null=null;
 const cancelRevision=ref(0),resetRevision=ref(0);
 const indexRevision=ref(0),responseIndexRevision=ref(0);
 const changed=computed(()=>Boolean(submitted.value&&JSON.stringify(submitted.value.payload)!==JSON.stringify(knowledgeBaseSearchRequest(query.value,options.value))));
 const indexChanged=computed(()=>response.value!==null&&responseIndexRevision.value!==indexRevision.value);
 const previous=computed(()=>Boolean(submitted.value&&attempted.value&&submitted.value.requestId!==attempted.value.requestId));
 function visibleOptions(value:KnowledgeBaseSearchOptions){options.value={...value};}
 function markIndexUpdated(){indexRevision.value++;}
 function cancel(){
  cancelRevision.value++;
  request?.abort();
  request=null;
  restoreRun?.();
  restoreRun=null;
 }
 function reset(){
  serial++;
  cancel();
  query.value='';
  options.value=defaultKnowledgeBaseSearchOptions();
  phase.value='idle';
  hasSearched.value=false;
  error.value=null;
  response.value=null;
  submitted.value=null;
  attempted.value=null;
  indexRevision.value=0;
  responseIndexRevision.value=0;
  resetRevision.value++;
 }
 async function run(repository:KnowledgeBasesRepository,id:string,value:KnowledgeBaseSearchOptions){
  if(!query.value.trim()||phase.value==='loading'||!repository.search)return;
  return execute(repository,id,{requestId:++serial,payload:knowledgeBaseSearchRequest(query.value,{...value}),summary:knowledgeBaseSearchSummary(value)});
 }
 async function execute(repository:KnowledgeBasesRepository,id:string,snapshot:KnowledgeBaseSearchSnapshot){
  const search=repository.search;if(!search)return;
  const current=request=new AbortController();
  const searchIndexRevision=indexRevision.value;
  const earlier={attempted:attempted.value,phase:phase.value,hasSearched:hasSearched.value,error:error.value};
  restoreRun=()=>{attempted.value=earlier.attempted;phase.value=earlier.phase;hasSearched.value=earlier.hasSearched;error.value=earlier.error;};
  attempted.value=snapshot;phase.value='loading';hasSearched.value=true;error.value=null;
  try{
   const result=await retryRead(signal=>search.call(repository,id,snapshot.payload,signal),current.signal);
   if(current!==request||current.signal.aborted)return;
   const issue=knowledgeBaseSearchIssue(result);
   if(!issue||result.documents.length){
    response.value=result;
    submitted.value=snapshot;
    responseIndexRevision.value=searchIndexRevision;
   }
   error.value=issue;
   phase.value=issue?'incomplete':'ready';
  }
  catch(cause){if(current===request&&!current.signal.aborted){error.value=cause instanceof Error?cause.message:'Couldn’t search this knowledge base.';phase.value='error';}}
  finally{if(current===request){request=null;restoreRun=null;}}
 }
 function retry(repository:KnowledgeBasesRepository,id:string){
  if(phase.value==='error'&&attempted.value)return execute(repository,id,attempted.value);
 }
 return{query,options,phase,hasSearched,error,response,submitted,attempted,changed,indexChanged,previous,cancelRevision,resetRevision,visibleOptions,markIndexUpdated,run,retry,cancel,reset};
}
export type KnowledgeBaseSearch=ReturnType<typeof createKnowledgeBaseSearch>;
