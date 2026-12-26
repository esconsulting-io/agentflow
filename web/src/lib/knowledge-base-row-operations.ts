import { shallowRef } from 'vue';
import type { KnowledgeBaseRefreshJob } from "./responses/knowledge-bases.ts";
import type { KnowledgeBaseSummary,KnowledgeBasesRepository } from './knowledge-bases.ts';
export interface KnowledgeBaseRowOperation {
  key:string;contextKey:string;targetLabel:string;id:string;name:string;kind:'refresh'|'delete';repository:KnowledgeBasesRepository;
  phase:'pending'|'accepted'|'rejected'|'uncertain';job:KnowledgeBaseRefreshJob|null;error:string|null;readbackError:string|null;
  checking:boolean;confirmed:boolean;rows:KnowledgeBaseSummary[]|null;readVersion:number;
}
const errorMessage=(error:unknown)=>error instanceof Error?error.message:'Request failed.';
const definite=(error:unknown)=>{const status=(error as {status_code?:number})?.status_code;return typeof status==='number'&&status>=400&&status<500&&![408,409,425].includes(status);};
export function rowOperationBusy(entry:KnowledgeBaseRowOperation|undefined):boolean {
  return Boolean(entry&&(entry.phase==='pending'||entry.phase==='uncertain'||entry.checking||entry.phase==='accepted'&&(!entry.confirmed||entry.kind==='delete'||entry.job&&['queued','processing'].includes(entry.job.status))));
}
export function createKnowledgeBaseRowOperations(){
  const entries=shallowRef<KnowledgeBaseRowOperation[]>([]);let serial=0;
  const latestRead=new Map<string,number>();
  const update=(key:string,patch:Partial<KnowledgeBaseRowOperation>)=>{entries.value=entries.value.map(entry=>entry.key===key?{...entry,...patch}:entry);};
  const find=(key:string)=>entries.value.find(entry=>entry.key===key)!;
  async function reconcile(key:string){
    const entry=find(key);if(!entry||entry.checking||entry.phase==='pending')return;
    update(key,{checking:true,readbackError:null});const version=++serial;latestRead.set(entry.contextKey,version);
    try{
      if(entry.kind==='refresh'&&entry.job&&entry.repository.refreshStatus){const job=await entry.repository.refreshStatus(entry.id,entry.job.job_id,new AbortController().signal);update(key,{job});}
      const rows=await entry.repository.list({include_unavailable:true,signal:new AbortController().signal});
      if(latestRead.get(entry.contextKey)!==version)return;
      const absent=!rows.some(row=>row.id===entry.id);
      update(key,{rows,readVersion:version,confirmed:true,...(entry.kind==='delete'&&entry.phase==='uncertain'?absent?{phase:'accepted' as const,error:null}:{phase:'rejected' as const,error:'Deletion was not confirmed. The record still exists; you can retry.'}:{}),...(entry.kind==='refresh'&&entry.phase==='uncertain'?{error:'Refresh outcome remains unknown. No job identity was returned; a list read cannot confirm completion.'}:{})});
    }catch(error){update(key,{readbackError:`List confirmation failed. ${errorMessage(error)}`});}
    finally{update(key,{checking:false});}
  }
  async function run(contextKey:string,targetLabel:string,repository:KnowledgeBasesRepository,row:KnowledgeBaseSummary,kind:'refresh'|'delete'){
    const key=JSON.stringify([contextKey,row.id]),prior=find(key);if(rowOperationBusy(prior))return prior;
    const entry:KnowledgeBaseRowOperation={key,contextKey,targetLabel,id:row.id,name:row.name,kind,repository,phase:'pending',job:null,error:null,readbackError:null,checking:false,confirmed:false,rows:null,readVersion:0};
    entries.value=[...entries.value.filter(entry=>entry.key!==key),entry];
    const action=kind==='refresh'?repository.refresh:repository.delete;
    if(kind==='refresh'&&!row.indexOperation){update(key,{phase:'rejected',error:'This source does not support reindexing.'});return find(key);}
    if(!action){update(key,{phase:'rejected',error:'This operation requires a connected SDK resource.'});return find(key);}
    try{
      const job=kind==='refresh'?await repository.refresh!(row.id,row.indexOperation!,new AbortController().signal):null;
      if(kind==='delete')await repository.delete!(row.id,new AbortController().signal);
      update(key,{phase:'accepted',job});
    }catch(error){update(key,{phase:definite(error)?'rejected':'uncertain',error:errorMessage(error)});}
    if(find(key).phase==='accepted')await reconcile(key);
    return find(key);
  }
  return{entries,run,reconcile};
}
export type KnowledgeBaseRowOperations=ReturnType<typeof createKnowledgeBaseRowOperations>;
