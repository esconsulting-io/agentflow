import type { BodyCreateKbFromFilesApiV1KnowledgeBasesPost as FileForm, BodyCreateKbFromUrlApiV1KnowledgeBasesFromUrlPost as WebsiteForm } from '@es-agentflow/sdk';
import type {KnowledgeBaseCreationOperation} from './knowledge-base-jobs.ts';
import { shallowRef } from 'vue';
import type { KnowledgeBaseCreateDraft } from './knowledge-base-create.ts';
import { mayContainPdf, effectiveKnowledgeBaseOverlap, normalizeKnowledgeBaseWebsiteUrl, parseKnowledgeBaseJson, splitKnowledgeBasePatterns } from './knowledge-base-create.ts';
import type { KnowledgeBaseSummary, KnowledgeBasesRepository } from './knowledge-bases.ts';
import { knowledgeBaseStatus } from './knowledge-bases.ts';

type StructuredFields = {
  visibility:'private'|'public';
  tags?:string[];
  multi_vector_fields?:string[];
  default_field_alphas?:Record<string,number>;
  enrichment_schema?:Record<string,unknown>;
  kb_metadata?:Record<string,unknown>;
};
export type KnowledgeBaseCreationPayload =
  | {source:'files'; options:Omit<FileForm, keyof StructuredFields | 'files'> & StructuredFields & {files:File[];image_text_model?:string}}
  | {source:'website'; options:Omit<WebsiteForm, keyof StructuredFields | 'include_patterns' | 'exclude_patterns'> & StructuredFields & {include_patterns?:string[]; exclude_patterns?:string[]}};
export interface KnowledgeBaseCreationReceipt { id:string|null; operation:KnowledgeBaseCreationOperation|null }
export class KnowledgeBaseCreationRejected extends Error {}
export function knowledgeBaseCreationPayload(draft:KnowledgeBaseCreateDraft,files:readonly File[]):KnowledgeBaseCreationPayload {
  const optionalNumber=(raw:string)=>raw.trim()?Number(raw):undefined;
  if(draft.visibility!=='private'&&draft.visibility!=='public')throw new KnowledgeBaseCreationRejected('Choose Private or Public.');
  const options={visibility:draft.visibility,...(draft.embeddingModel?{embedding_model:draft.embeddingModel}:{}),name:draft.name,description:draft.description||undefined,group:draft.group||undefined,tags:splitKnowledgeBasePatterns(draft.tags),icon:draft.icon||undefined,icon_color:draft.iconColor||undefined,
    chunk_size:optionalNumber(draft.chunkSize),overlap_percentage:effectiveKnowledgeBaseOverlap(draft)?.percentage,chunking_strategy:draft.chunkStrategy||undefined,vector_db_type:draft.vectorDatabase||undefined,
    enable_llm_enrichment:draft.autoLabels,enrichment_schema:parseKnowledgeBaseJson(draft.enrichmentSchema),kb_metadata:parseKnowledgeBaseJson(draft.metadata),
    multi_vector_fields:draft.multiVector?[...draft.multiVectorFields]:[],default_field_alphas:draft.multiVector?Object.fromEntries(Object.entries(draft.fieldAlphas).filter(([,value])=>value.trim()).map(([key,value])=>[key,Number(value)])):{} } as const;
  if(draft.source==='files'){
    const imageText=draft.imageTextModel!=='workspace'&&files.some(mayContainPdf)?{image_text_model:draft.imageTextModel}:{};
    return{source:'files',options:{...options,...imageText,files:[...files]}};
  }
  return{source:'website',options:{...options,website_url:normalizeKnowledgeBaseWebsiteUrl(draft.websiteUrl),max_crawl_depth:optionalNumber(draft.maxDepth),max_crawl_pages:optionalNumber(draft.maxPages),crawl_delay:optionalNumber(draft.crawlDelay),include_patterns:splitKnowledgeBasePatterns(draft.includePatterns),exclude_patterns:splitKnowledgeBasePatterns(draft.excludePatterns)}};
}
export interface KnowledgeBaseCreation {
  submissionId:string; contextKey:string; targetLabel:string; name:string; repository:KnowledgeBasesRepository;
  draft:KnowledgeBaseCreateDraft; files:readonly File[]; payload:KnowledgeBaseCreationPayload;
  phase:'preparing'|'submitting'|'accepted'|'rejected'|'uncertain'; key:string|null; id:string|null;
  operation:KnowledgeBaseCreationOperation|null; error:string|null; checking:boolean; listed:boolean; removed:boolean;
  indexingOutcome: 'Ready' | 'Failed' | 'Cancelled' | null;
}
function message(error:unknown):string {return error instanceof Error?error.message:'Creation could not be completed.';}
function definiteRejection(error:unknown):boolean {
  if(error instanceof KnowledgeBaseCreationRejected)return true;
  const status=(error as {status_code?:number})?.status_code;
  return typeof status==='number'&&status>=400&&status<500&&![408,409,425].includes(status);
}
export function createKnowledgeBaseCreationStore(){
  const entries=shallowRef<KnowledgeBaseCreation[]>([]);
  const update=(id:string,patch:Partial<KnowledgeBaseCreation>)=>{entries.value=entries.value.map(entry=>entry.submissionId===id?{...entry,...patch}:entry);};
  const find=(id:string)=>entries.value.find(entry=>entry.submissionId===id)!;
  async function dispatch(id:string){
    const entry=find(id);
    if(!entry.repository.create){update(id,{phase:'rejected',error:'Knowledge base creation requires a connected SDK resource.'});return find(id);}
    update(id,{phase:'submitting',error:null});
    try{const receipt=await entry.repository.create(entry.payload,entry.key,new AbortController().signal);update(id,{phase:'accepted',id:receipt.id,operation:receipt.operation,error:null});}
    catch(error){update(id,{phase:definiteRejection(error)?'rejected':'uncertain',error:message(error)});}
    return find(id);
  }
  async function submit(contextKey:string,targetLabel:string,repository:KnowledgeBasesRepository,draft:KnowledgeBaseCreateDraft,files:readonly File[]){
    const snapshot=JSON.parse(JSON.stringify(draft)) as KnowledgeBaseCreateDraft,submissionId=crypto.randomUUID();
    entries.value=[...entries.value,{submissionId,contextKey,targetLabel,repository,draft:snapshot,files:[...files],payload:knowledgeBaseCreationPayload(snapshot,files),name:snapshot.name,phase:'preparing',key:null,id:null,operation:null,error:null,checking:false,listed:false,removed:false,indexingOutcome:null}];
    let operations=false;try{operations=await repository.creationOperations?.(new AbortController().signal)===true;}catch{}
    update(submissionId,{key:operations?crypto.randomUUID():null});
    return dispatch(submissionId);
  }
  async function check(id:string){
    const entry=find(id);if(!entry||entry.checking||['preparing','submitting'].includes(entry.phase))return;
    update(id,{checking:true});
    try{
      if(entry.operation&&entry.repository.operation){const operation=await entry.repository.operation(entry.operation.id,new AbortController().signal);update(id,{phase:'accepted',operation,id:operation.knowledge_base_id||null,error:null});}
      else if(entry.phase==='uncertain'&&entry.key){await dispatch(id);}
      else if(entry.phase==='uncertain'){
        await entry.repository.list({include_unavailable:true,signal:new AbortController().signal});
        update(id,{error:'Status remains unknown. The original request cannot be safely repeated. Verify the original workspace before creating again.'});
      }
    }catch(error){update(id,{error:`Couldn’t check creation status. ${message(error)}`});}
    finally{update(id,{checking:false});}
  }
  function observeRecords(contextKey: string, records: readonly KnowledgeBaseSummary[], source: 'list' | 'detail') {
    if (!entries.value.length) return;
    const statuses = new Map(records.map(record => [record.id, record.status]));
    let changed = false;
    const updated = entries.value.map(entry => {
      if (entry.contextKey !== contextKey || !entry.id || entry.removed) return entry;
      const status = statuses.get(entry.id);
      if (status === undefined) return entry;

      const label = knowledgeBaseStatus({ status, requires_refresh: false }).label;
      const outcome = label === 'Ready' || label === 'Failed' || label === 'Cancelled' ? label : null;
      const indexingOutcome = entry.indexingOutcome ?? outcome;
      const listed = entry.listed || source === 'list';
      if (indexingOutcome === entry.indexingOutcome && listed === entry.listed) return entry;
      changed = true;
      return { ...entry, indexingOutcome, listed };
    });
    if (changed) entries.value = updated;
  }
  function needsPolling(contextKey: string) {
    return entries.value.some(entry => entry.contextKey === contextKey && entry.phase === 'accepted' && entry.id &&
      !entry.removed && (!entry.listed || !entry.indexingOutcome));
  }
  function markDeleted(contextKey:string,id:string){entries.value=entries.value.map(entry=>entry.contextKey===contextKey&&entry.id===id&&!entry.removed?{...entry,removed:true}:entry);}
  function pending(contextKey:string):KnowledgeBaseSummary[]{return entries.value.filter(entry=>entry.contextKey===contextKey&&entry.phase==='accepted'&&entry.id&&!entry.listed&&!entry.removed).map(entry=>({id:entry.id!,name:entry.name,description:entry.draft.description,group:entry.draft.group,files:0,chunks:0,updatedAt:'',status:'processing',requires_refresh:false,icon:entry.draft.icon,iconColor:entry.draft.iconColor}));}
  return{entries,submit,check,observeRecords,needsPolling,markDeleted,pending};
}
export type KnowledgeBaseCreationStore=ReturnType<typeof createKnowledgeBaseCreationStore>;
