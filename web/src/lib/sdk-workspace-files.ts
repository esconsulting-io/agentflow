import type {WorkspaceSession} from './core-session.ts';
import { hasSessionAuthorization } from "./local-session.ts";
import {createClient,getSettingsApiV1SettingsGet,listUniversalAttachmentsApiV1AttachmentsGet,
 getUniversalAttachmentDetailsApiV1AttachmentsFileIdGet,getUniversalAttachmentFileMetadataApiV1AttachmentsFileIdMetadataGet,
 getUniversalAttachmentContentApiV1AttachmentsFileIdContentGet,downloadUniversalAttachmentApiV1AttachmentsFileIdDownloadGet,
 getUniversalAttachmentPolicyApiV1AttachmentsPolicyGet,uploadUniversalAttachmentApiV1AttachmentsPost,
 deleteUniversalAttachmentApiV1AttachmentsFileIdDelete,type AttachmentResponse,type AttachmentDetailMetadata} from '@es-agentflow/sdk';
import {readResponseError} from './read-recovery.ts';
import {toRaw} from 'vue';
import {scopeSelectionHeaders} from './scoped-sdk.ts';
import {validateContext,type WorkspaceContext} from './workspace-scope.ts';
import {FilesSessionChangedError,FilesWriteError,workspaceFilePreviewKind,workspaceFilesPageSize,type WorkspaceFile,type WorkspaceFileIdentity,type WorkspaceFilesRepository} from './workspace-files.ts';
const retiredSessions=new WeakSet<WorkspaceSession>();
export function retireSdkFilesSession(session:WorkspaceSession){retiredSessions.add(session);}
const idPattern=/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
function record(value:unknown):Record<string,unknown>{if(!value||typeof value!=='object'||Array.isArray(value))throw Error('Invalid Files response.');return value as Record<string,unknown>;}
function validFile(value:unknown){const r=record(value);if(typeof r.file_id!=='string'||!idPattern.test(r.file_id)||typeof r.original_name!=='string'||!r.original_name||typeof r.file_type!=='string'||!Number.isSafeInteger(r.file_size)||Number(r.file_size)<0||typeof r.uploaded_at!=='string'||!Number.isFinite(Date.parse(r.uploaded_at))||!['processing','ready','unavailable'].includes(String(r.processing_status))||typeof r.content_preview_truncated!=='boolean'||'id'in r&&r.id!==r.file_id||'filename'in r&&r.filename!==r.original_name||'size'in r&&r.size!==r.file_size)throw Error('Incomplete or conflicting Files metadata.');return r;}
function fileIdentity(value:unknown):WorkspaceFileIdentity{const r=record(value);if(typeof r.file_id!=='string'||!idPattern.test(r.file_id)||typeof r.original_name!=='string'||!r.original_name||typeof r.file_type!=='string'||!Number.isSafeInteger(r.file_size)||Number(r.file_size)<0)throw Error('Invalid saved file identity.');return{id:r.file_id,name:r.original_name,type:r.file_type,size:Number(r.file_size)};}
function mapFile(value:AttachmentResponse|AttachmentDetailMetadata):WorkspaceFile{
 const {file_id:id,original_name:name,file_type:type,file_size:size}=value;
 if(!value.processing_status||typeof value.content_preview_truncated!=='boolean')throw Error('Incomplete file status.');
 return{id,name,type,size,uploadedAt:new Date(value.uploaded_at).toISOString(),processing:value.processing_status,error:value.processing_error??null,truncated:value.content_preview_truncated};
}
function status(error:unknown){return error instanceof Error&&'status' in error?error.status:undefined;}
export function createSdkFilesRepository(options:{client:WorkspaceSession;session:WorkspaceSession;context:WorkspaceContext;fetch?:typeof fetch}):WorkspaceFilesRepository{
 const context:WorkspaceContext=structuredClone({provider:toRaw(options.context.provider),path:options.context.path?toRaw(options.context.path):null});if(context.path)context.path=validateContext(context.provider,context.path);
 const tenant=new Headers(options.client.transport.extra_headers).get('x-agentflow-tenant'),lifetime=new AbortController();let retired=false,owner:string|null=null;
 function retire(){retired=true;lifetime.abort();}
 function active(signal:AbortSignal){if(retired||retiredSessions.has(options.session))throw new FilesSessionChangedError();signal.throwIfAborted();}
 async function checked<T>(signal:AbortSignal,operation:()=>Promise<T>){active(signal);try{const value=await operation();active(signal);return value;}catch(error){active(signal);throw error;}}
 async function client(signal:AbortSignal){
  active(signal);const headers=await options.client.auth.headers();active(signal);const fixed={...headers},extra_headers={...options.client.transport.extra_headers};
  if(!hasSessionAuthorization(options.client, new Headers(fixed))||new Headers(extra_headers).get('x-agentflow-tenant')!==tenant){retire();throw new FilesSessionChangedError();}
  let identity:unknown;
  const capture:typeof fetch=async(input,init)=>{
   active(signal);const response=await(options.fetch??fetch)(input,{...init,cache:'no-store',signal:AbortSignal.any([signal,lifetime.signal,...(init?.signal?[init.signal]:[])])});active(signal);
   if(response.status===401||response.status===403){retire();throw new FilesSessionChangedError();}
   const path=new URL(typeof input==='string'?input:input instanceof URL?input:input.url).pathname;
   if(response.ok&&path.endsWith('/api/v1/settings'))identity=await response.clone().json();
   if(response.ok&&path.includes('/api/v1/attachments')&&!path.endsWith('/download')&&init?.method!=='DELETE'){
    const raw=record(await response.clone().json());
    if(path.endsWith('/policy')){if(!Number.isSafeInteger(raw.max_file_size_bytes)||Number(raw.max_file_size_bytes)<1||!Number.isSafeInteger(raw.max_file_count)||Number(raw.max_file_count)<1)throw Error('Invalid upload policy.');}
    else if(path.endsWith('/metadata'))fileIdentity(raw);
    else if(path.endsWith('/attachments')&&init?.method==='POST')validFile(raw);
    else if(path.endsWith('/attachments')){if(!Array.isArray(raw.attachments)||!Number.isSafeInteger(raw.total_count)||Number(raw.total_count)<0)throw Error('Invalid Files page.');raw.attachments.forEach(validFile);const q=record(raw.query_params);if(!Number.isSafeInteger(q.offset)||!Number.isSafeInteger(q.limit)||Number(q.offset)<0||Number(q.limit)<1)throw Error('Invalid Files paging.');}
    else if(path.endsWith('/content')){if(typeof raw.filename!=='string'||typeof raw.file_path!=='string'||typeof raw.content!=='string'||!Number.isSafeInteger(raw.size)||Number(raw.size)<0||!['processing','ready','unavailable'].includes(String(raw.processing_status)))throw Error('Invalid extracted file content.');}
    else validFile(raw.metadata);
   }
   return response;
  };
  const selected=new Headers(Object.fromEntries(Object.entries(extra_headers).filter(([key])=>!key.toLowerCase().startsWith('x-agentflow-scope-'))));
  for(const [key,value] of Object.entries({...scopeSelectionHeaders(context.path),...fixed}))selected.set(key,value);
  const sdk=createClient({baseUrl:options.client.endpoint,headers:selected,throwOnError:true,fetch:async(input,init)=>{
   const req=new Request(input,init);
   const headers=new Headers(req.headers);
   const multipart=headers.get('content-type')?.startsWith('multipart/form-data');
   const body=multipart?await req.formData():undefined;
   if(multipart)headers.delete('content-type');
   const response=await capture(req.url,{method:req.method,headers,body,signal:AbortSignal.any([req.signal,AbortSignal.timeout(Math.ceil(options.client.transport.timeout*1000))])});
   if(!response.ok)throw readResponseError('Workspace file request failed.',response);
   return response;
  }});
  await checked(signal,()=>getSettingsApiV1SettingsGet({client:sdk,signal}));const facts=identity&&typeof identity==='object'&&!Array.isArray(identity)?identity as Record<string,unknown>:null;
  if(!facts||typeof facts.user_id!=='string'||!facts.user_id||typeof facts.tenant_name!=='string'||!facts.tenant_name||tenant!==null&&facts.tenant_name!==tenant){retire();throw new FilesSessionChangedError();}
  const current=JSON.stringify([facts.tenant_name,facts.user_id]);if(owner!==null&&owner!==current){retire();throw new FilesSessionChangedError();}owner=current;return sdk;
 }
 async function detail(sdk:ReturnType<typeof createClient>,id:string,signal:AbortSignal){if(!idPattern.test(id))throw Error('Invalid file ID.');try{const {data:value}=await checked(signal,()=>getUniversalAttachmentDetailsApiV1AttachmentsFileIdGet({client:sdk,path:{file_id:id},signal,throwOnError:true}));if(value.metadata.file_id!==id)throw Error('File identity changed.');return mapFile(value.metadata);}catch(error){if(status(error)===404)return null;throw error;}}
 async function inspect(sdk:ReturnType<typeof createClient>,id:string,signal:AbortSignal){if(!idPattern.test(id))throw Error('Invalid file ID.');try{const value=fileIdentity((await checked(signal,()=>getUniversalAttachmentFileMetadataApiV1AttachmentsFileIdMetadataGet({client:sdk,path:{file_id:id},signal,throwOnError:true}))).data);if(value.id!==id)throw Error('File identity changed.');return value;}catch(error){if(status(error)===404)return null;throw error;}}
 function rejected(error:unknown):never{if(error instanceof FilesSessionChangedError)throw error;throw new FilesWriteError('rejected');}
 async function writeClient(signal:AbortSignal){try{return await client(signal);}catch(error){rejected(error);}}
 function writeError(error:unknown):never{if(error instanceof FilesSessionChangedError)throw error;if([400,413,415,422].includes(Number(status(error))))throw new FilesWriteError('rejected');throw new FilesWriteError('uncertain');}
 return{key:crypto.randomUUID(),retire,
  async list(query,signal){
   const sdk=await client(signal);
   const {data:page}=await checked(signal,()=>listUniversalAttachmentsApiV1AttachmentsGet({client:sdk,signal,throwOnError:true,query:{query:query.query||undefined,file_type:query.type||undefined,size_category:query.size||undefined,offset:query.offset,limit:workspaceFilesPageSize}}));
   const files=page.attachments.map(mapFile);
   const expectedCount=Math.max(0,Math.min(workspaceFilesPageSize,page.total_count-query.offset));
   if(page.query_params.offset!==query.offset||files.length!==expectedCount||files.length>Number(page.query_params.limit)||new Set(files.map(file=>file.id)).size!==files.length)throw Error('Files paging is inconsistent.');
   return{files,total:page.total_count,offset:query.offset};
  },
  async read(id,signal){
   const sdk=await client(signal),file=await detail(sdk,id,signal);
   if(!file)return null;
   const kind=workspaceFilePreviewKind(file);
   if(file.processing!=='ready'||(kind&&kind!=='text'))return{file,text:null};
   const {data:content}=await checked(signal,()=>getUniversalAttachmentContentApiV1AttachmentsFileIdContentGet({client:sdk,path:{file_id:id},signal,throwOnError:true}));
   if(content.file_path!==`attachment/${id}`||content.filename!==file.name||content.size!==file.size)throw Error('File preview identity changed.');
   return{file:{...file,processing:content.processing_status??file.processing,error:content.processing_error??file.error,truncated:file.truncated||content.content_preview_truncated===true},text:content.processing_status==='ready'?content.content:null};
  },
  async download(file,signal){
   const sdk=await client(signal),current=await detail(sdk,file.id,signal);
   if(!current||current.name!==file.name||current.type!==file.type||current.size!==file.size)throw Error('The selected file changed. Reload it before downloading.');
   const {data:blob}=await checked(signal,()=>downloadUniversalAttachmentApiV1AttachmentsFileIdDownloadGet({client:sdk,path:{file_id:file.id},signal,parseAs:'blob',throwOnError:true}));
   const bytes=await checked(signal,async()=>new Uint8Array(await blob.arrayBuffer()));
   if(bytes.byteLength!==current.size)throw Error('The downloaded file size did not match its saved record.');
   return bytes;
  },
  async policy(signal){const sdk=await client(signal),{data:value}=await checked(signal,()=>getUniversalAttachmentPolicyApiV1AttachmentsPolicyGet({client:sdk,signal,throwOnError:true}));return{maxBytes:value.max_file_size_bytes,maxFiles:value.max_file_count};},
  async inspect(id,signal){return inspect(await client(signal),id,signal);},
  async upload(file,signal){const sdk=await writeClient(signal);try{return mapFile((await checked(signal,()=>uploadUniversalAttachmentApiV1AttachmentsPost({client:sdk,signal,body:{file},throwOnError:true}))).data);}catch(error){writeError(error);}},
  async remove(file,signal){const sdk=await writeClient(signal);let current:WorkspaceFileIdentity|null;try{current=await inspect(sdk,file.id,signal);}catch(error){rejected(error);}if(!current)return;if(current.name!==file.name||current.size!==file.size)throw new FilesWriteError('rejected');try{await checked(signal,()=>deleteUniversalAttachmentApiV1AttachmentsFileIdDelete({client:sdk,path:{file_id:file.id},signal,throwOnError:true}));}catch(error){if(status(error)===404)return;writeError(error);}},
 };
}
