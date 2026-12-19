import { shallowRef } from 'vue';
import type { KnowledgeBaseContentPage, KnowledgeBaseDocumentJob, KnowledgeBaseFile } from "./responses/knowledge-bases.ts";
import type { KnowledgeBaseRecord,KnowledgeBasesRepository } from './knowledge-bases.ts';
export interface KnowledgeBaseFileRow {id:string;name:string;knowledgeBase:string;type:string;updated:string;documentId:string|null;generation:string|null;path:string|null;contentType:string;source:KnowledgeBaseFile}
export type KnowledgeBaseFileSort={field:'name'|'knowledgeBase'|'type'|'updated';direction:'asc'|'desc'}|null;
export function knowledgeBaseFileRows(files:readonly KnowledgeBaseFile[],record:KnowledgeBaseRecord):KnowledgeBaseFileRow[]{
 const seen=new Map<string,number>();
 return files.map((file,index)=>{const name=file.display_name||file.filename||file.filepath||'Untitled file',base=file.document_id||file.filepath||`row-${index}`,occurrence=seen.get(base)??0;seen.set(base,occurrence+1);const rawType=file.file_type??file.media_type??'',normalized=rawType.trim().toLowerCase().replace(/^\./,'');const modified=file.last_modified??file.created_at;const date=modified?new Date(modified):null;
 return{id:JSON.stringify([record.id,base,occurrence]),name,knowledgeBase:record.name,type:normalized||(name.includes('.')?name.split('.').at(-1)!.toLowerCase():'—'),updated:date&&Number.isFinite(date.getTime())?date.toLocaleString():'—',documentId:file.document_id,generation:'source_generation'in file&&typeof file.source_generation==='string'?file.source_generation:null,path:file.filepath,contentType:file.media_type??file.file_type??'',source:file};});
}
export function visibleKnowledgeBaseFiles(rows:readonly KnowledgeBaseFileRow[],query:string,sort:KnowledgeBaseFileSort):KnowledgeBaseFileRow[]{
 const normalized=query.trim().toLocaleLowerCase(),filtered=rows.filter(row=>[row.name,row.knowledgeBase,row.contentType].some(value=>value.toLocaleLowerCase().includes(normalized)));
 return sort?[...filtered].sort((a,b)=>a[sort.field].localeCompare(b[sort.field],undefined,{numeric:true,sensitivity:'base'})*(sort.direction==='asc'?1:-1)):filtered;
}
export interface KnowledgeBaseFileSnapshot {record:KnowledgeBaseRecord;files:KnowledgeBaseFile[];content:KnowledgeBaseContentPage}
export interface KnowledgeBaseFileOperation {
 key:string;contextKey:string;targetLabel:string;kbId:string;kbName:string;kind:'upload'|'delete';documentId:string|null;fileName:string;
 repository:KnowledgeBasesRepository;files:readonly File[];beforeFiles:readonly KnowledgeBaseFile[];
 phase:'pending'|'accepted'|'rejected'|'uncertain';job:KnowledgeBaseDocumentJob|null;error:string|null;readbackError:string|null;confirmed:boolean;checking:boolean;
 snapshot:KnowledgeBaseFileSnapshot|null;readVersion:number;
}
export function knowledgeBaseFileOperationBusy(entry:KnowledgeBaseFileOperation|undefined):boolean{return Boolean(entry&&(entry.phase==='pending'||entry.phase==='uncertain'||entry.checking||entry.phase==='accepted'&&!entry.confirmed));}
const message=(error:unknown)=>error instanceof Error?error.message:'Request failed.';
const definite=(error:unknown)=>{const status=(error as {status_code?:number})?.status_code;return typeof status==='number'&&status>=400&&status<500&&![408,409,425].includes(status);};
function uploadedFilesConfirmed(entry:KnowledgeBaseFileOperation,files:readonly KnowledgeBaseFile[]):boolean{
 const previous=new Set(entry.beforeFiles.map(file=>file.document_id).filter(Boolean));
 const candidates=[...new Map(files.filter(file=>file.document_id&&!previous.has(file.document_id)&&['completed','complete','ready'].includes(file.processing_status?.toLowerCase()??'')).map(file=>[file.document_id,file])).values()];
 for(const selected of entry.files){const index=candidates.findIndex(file=>(file.filename||file.display_name)===selected.name&&file.size_bytes===selected.size);if(index<0)return false;candidates.splice(index,1);}return true;
}
export function createKnowledgeBaseFileOperations(){
 const entries=shallowRef<KnowledgeBaseFileOperation[]>([]),latestRead=new Map<string,number>();let serial=0;
 const find=(key:string)=>entries.value.find(entry=>entry.key===key)!;
 const update=(key:string,patch:Partial<KnowledgeBaseFileOperation>)=>{entries.value=entries.value.map(entry=>entry.key===key?{...entry,...patch}:entry);};
 async function reconcile(key:string){
  const entry=find(key);if(!entry||entry.checking||entry.phase==='pending')return;
  update(key,{checking:true,readbackError:null});const version=++serial,target=JSON.stringify([entry.contextKey,entry.kbId]);latestRead.set(target,version);
  const controller=new AbortController();
  try{
   const [record,files,content]=await Promise.all([entry.repository.retrieve(entry.kbId,controller.signal),entry.repository.files(entry.kbId,controller.signal),entry.repository.content(entry.kbId,controller.signal)]);
   if(latestRead.get(target)!==version)return;
   const confirmed=entry.kind==='delete'?!files.some(file=>file.document_id===entry.documentId):entry.phase==='accepted'&&uploadedFilesConfirmed(entry,files);
   update(key,{snapshot:{record,files,content},readVersion:version,confirmed,...(entry.kind==='delete'&&entry.phase==='uncertain'&&confirmed?{phase:'accepted' as const,error:null}:{}),...(entry.phase==='uncertain'&&entry.kind==='upload'?{error:'Upload outcome remains unknown. A file list cannot safely identify a lost upload request; do not repeat it.'}:{})});
  }catch(error){update(key,{readbackError:`Detail confirmation failed. ${message(error)}`});controller.abort();}
  finally{update(key,{checking:false});}
 }
 async function run(contextKey:string,targetLabel:string,repository:KnowledgeBasesRepository,record:KnowledgeBaseRecord,beforeFiles:readonly KnowledgeBaseFile[],action:{kind:'upload';files:readonly File[]}|{kind:'delete';file:KnowledgeBaseFileRow}){
  if(action.kind==='upload'&&!action.files.length||action.kind==='delete'&&(!action.file.documentId||!action.file.generation))return;
  const key=JSON.stringify([contextKey,record.id,action.kind==='upload'?'upload':action.file.documentId]);if(knowledgeBaseFileOperationBusy(find(key)))return;
  const entry:KnowledgeBaseFileOperation={key,contextKey,targetLabel,repository,kbId:record.id,kbName:record.name,kind:action.kind,documentId:action.kind==='delete'?action.file.documentId:null,fileName:action.kind==='delete'?action.file.name:action.files.map(file=>file.name).join(', '),files:action.kind==='upload'?[...action.files]:[],beforeFiles:[...beforeFiles],phase:'pending',job:null,error:null,readbackError:null,confirmed:false,checking:false,snapshot:null,readVersion:0};
  entries.value=[...entries.value.filter(entry=>entry.key!==key),entry];
  if(action.kind==='upload'&&!repository.upload||action.kind==='delete'&&!repository.removeDocument){update(key,{phase:'rejected',error:'This operation requires a connected SDK resource.'});return;}
  try{let job:KnowledgeBaseDocumentJob|null=null;if(action.kind==='upload')job=await repository.upload!(record.id,[...action.files],new AbortController().signal);else await repository.removeDocument!(record.id,action.file.documentId!,action.file.generation!,new AbortController().signal);update(key,{phase:'accepted',job});}
  catch(error){update(key,{phase:definite(error)||action.kind==='delete'&&(error as {status_code?:number})?.status_code===409?'rejected':'uncertain',error:message(error)});}
  if(find(key).phase==='accepted')await reconcile(key);
 }
 return{entries,run,reconcile};
}
export type KnowledgeBaseFileOperations=ReturnType<typeof createKnowledgeBaseFileOperations>;
