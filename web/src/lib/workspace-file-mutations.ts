import {FilesSessionChangedError,FilesWriteError,workspaceFileTypes,workspaceFilesPageSize,type WorkspaceFile,type WorkspaceFileIdentity,type WorkspaceFilesRepository,type WorkspaceUploadPolicy} from './workspace-files.ts';
export interface QueuedWorkspaceFile {id:string;file:File;fingerprint:string;phase:'selected'|'invalid'|'uploading'|'checking'|'saved'|'rejected'|'uncertain';message:string;collision:boolean;saved:WorkspaceFile|null}
const mime:Record<string,string[]>={'.txt':['text/plain'],'.md':['text/markdown','text/x-markdown','text/plain'],'.csv':['text/csv','application/csv','application/vnd.ms-excel'],'.json':['application/json','text/json'],'.html':['text/html'],'.pdf':['application/pdf'],'.docx':['application/vnd.openxmlformats-officedocument.wordprocessingml.document'],'.pptx':['application/vnd.openxmlformats-officedocument.presentationml.presentation'],'.xls':['application/vnd.ms-excel'],'.xlsx':['application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'],'.jpg':['image/jpeg'],'.jpeg':['image/jpeg'],'.png':['image/png'],'.webp':['image/webp'],'.mp4':['video/mp4'],'.webm':['video/webm','audio/webm'],'.mp3':['audio/mpeg','audio/mp3'],'.wav':['audio/wav','audio/x-wav','audio/wave'],'.ogg':['audio/ogg','video/ogg','application/ogg'],'.m4a':['audio/mp4','audio/m4a','audio/x-m4a'],'.vtt':['text/vtt','text/plain']};
function invalid(file:File,policy:WorkspaceUploadPolicy){const extension=file.name.toLowerCase().match(/\.[^.]+$/)?.[0]??'',type=file.type.toLowerCase().split(';')[0]??'';return !file.name.trim()||file.name!==file.name.trim()||/[\\/\u0000-\u001f]/.test(file.name)||['.','..'].includes(file.name)?'Rename this file before uploading.':!workspaceFileTypes.some(value=>value===extension)?'This file extension is not supported.':file.size>policy.maxBytes?'This file exceeds the upload size limit.':type&&type!=='application/octet-stream'&&!mime[extension]?.includes(type)?'The file type does not match its extension.':'';}
export function createWorkspaceFileMutations(repository:WorkspaceFilesRepository,changed:()=>void,events:{saved?:()=>void;uploadComplete?:()=>void;removed?:(id:string)=>void}={}){
 const state={policy:null as WorkspaceUploadPolicy|null,policyLoading:false,policyError:'',items:[] as QueuedWorkspaceFile[],selecting:false,running:false,checking:false,retired:false,message:'',deletion:{phase:'idle' as 'idle'|'deleting'|'uncertain'|'rejected',file:null as WorkspaceFileIdentity|null,message:''}};
 let alive=true,operation:AbortController|null=null,policyRequest:AbortController|null=null;
 const active=(request:AbortController)=>alive&&operation===request&&!request.signal.aborted;
 const busy=()=>state.selecting||state.running||state.checking||state.deletion.phase==='deleting';
 const uncertain=()=>state.items.some(item=>item.phase==='uncertain')||state.deletion.phase==='uncertain';
 function retire(){if(!alive)return;alive=false;operation?.abort();policyRequest?.abort();state.items=[];state.policy=null;state.policyLoading=false;state.selecting=false;state.running=false;state.checking=false;state.retired=true;state.deletion={phase:'idle',file:null,message:''};state.message='The original Files session ended. Reopen the workspace.';changed();}
 function failure(error:unknown){if(error instanceof FilesSessionChangedError){retire();return true;}return false;}
 async function loadPolicy(){if(!alive)return;policyRequest?.abort();const request=policyRequest=new AbortController();state.policyLoading=true;state.policyError='';changed();try{const policy=await repository.policy(request.signal);if(alive&&policyRequest===request&&!request.signal.aborted)state.policy=policy;}catch(error){if(!alive||policyRequest!==request||request.signal.aborted||failure(error))return;state.policy=null;state.policyError='Couldn’t load upload limits. Try again.';}finally{if(alive&&policyRequest===request){state.policyLoading=false;changed();}}}
 async function hasCollision(file:File,signal:AbortSignal){
  for(let offset=0;!signal.aborted;offset+=workspaceFilesPageSize){
   const page=await repository.list({query:file.name,type:'',size:'',offset},signal);
   if(page.files.some(item=>item.name===file.name&&item.size===file.size))return true;
   if(offset+workspaceFilesPageSize>=page.total)return false;
   if(page.offset!==offset||page.files.length!==workspaceFilesPageSize)throw Error('File search returned an incomplete page.');
  }
  return false;
 }
 async function select(files:readonly File[]){
  if(!alive||busy()||uncertain()||!state.policy||state.policyLoading)return;
  if(files.length+state.items.length>state.policy.maxFiles){state.message=`Choose at most ${state.policy.maxFiles} files in this queue.`;changed();return;}
  operation?.abort();const request=operation=new AbortController();state.selecting=true;state.message='';changed();
  try{
   const policy=state.policy;
   const seenFingerprints=new Set(state.items.map(item=>item.fingerprint).filter(Boolean));
   for(let start=0;start<files.length;start+=4){
    const batch=files.slice(start,start+4);
    const hashed=await Promise.all(batch.map(async file=>{
     let message=invalid(file,policy),fingerprint='';
     if(!message){
      try{
       const hash=await crypto.subtle.digest('SHA-256',await file.arrayBuffer());
       fingerprint=file.name+'\0'+[...new Uint8Array(hash)].map(value=>value.toString(16).padStart(2,'0')).join('');
      }catch{message='Couldn’t read this local file. Choose it again.';}
     }
     return{file,message,fingerprint,collision:false};
    }));
    if(!active(request))return;
    for(const item of hashed){
     if(!item.message&&item.fingerprint&&seenFingerprints.has(item.fingerprint)){
      item.message='This exact file is already in the queue.';
     }
     if(item.fingerprint)seenFingerprints.add(item.fingerprint);
    }
    await Promise.all(hashed.map(async item=>{
     if(item.message)return;
     try{item.collision=await hasCollision(item.file,request.signal);}
     catch(error){
      if(!active(request)||failure(error))return;
      item.message='Couldn’t check for files with this name. Remove this file and choose it again.';
     }
    }));
    if(!active(request))return;
    for(const item of hashed){
     const collision=item.message?false:item.collision;
     state.items.push({id:crypto.randomUUID(),file:item.file,fingerprint:item.fingerprint,phase:item.message?'invalid':'selected',
      message:item.message||(collision?'A file with this name and size is already listed. Its contents may differ.':''),collision,saved:null});
    }
    changed();
   }
  }finally{if(active(request)){state.selecting=false;changed();}}
 }
 function persisted(item:QueuedWorkspaceFile,value:WorkspaceFileIdentity|null){return Boolean(item.saved&&value&&value.id===item.saved.id&&value.name===item.saved.name&&value.size===item.file.size&&value.size===item.saved.size);}
 const savedItem=(item:QueuedWorkspaceFile)=>item.phase==='saved';
 function notifyUploadComplete(){
  if(state.items.length&&state.items.every(savedItem))events.uploadComplete?.();
 }
 async function confirm(item:QueuedWorkspaceFile,request:AbortController){if(!item.saved)return;const value=await repository.inspect(item.saved.id,request.signal);if(!active(request))return;if(persisted(item,value)){item.phase='saved';item.message=item.saved.processing==='ready'?'':item.saved.processing==='processing'?'Processing may still be in progress.':'Extracted content is unavailable.';events.saved?.();}else{item.phase='uncertain';item.message='This upload is not yet confirmed. Check its saved state before adding it again.';}}
 async function run(items:QueuedWorkspaceFile[],allowCollisions=false){
  if(!alive||busy()||uncertain()||!state.policy||state.policyLoading)return;
  if(items.some(item=>item.collision)&&!allowCollisions){state.message='Review the possible existing files before uploading.';changed();return;}
  operation?.abort();const request=operation=new AbortController();state.running=true;state.message='';changed();
  try{for(const item of items){if(!active(request)||item.phase!=='selected')break;item.phase='uploading';item.message='Uploading file…';changed();try{const saved=await repository.upload(item.file,request.signal);if(!active(request))return;item.saved=saved;item.phase='checking';item.message='Checking saved file…';changed();await confirm(item,request);}catch(error){if(!active(request)||failure(error))return;if(!item.saved&&error instanceof FilesWriteError&&error.kind==='rejected'){item.phase='rejected';item.message='The upload was rejected. The local file is retained for an explicit retry.';}else{item.phase='uncertain';item.message=item.saved?'The saved file could not be confirmed. Check its saved state.':'The upload may have reached the service, but no file ID was confirmed. Review Files before adding it again.';}}changed();if(!savedItem(item))break;}}
  finally{if(active(request)){state.running=false;changed();notifyUploadComplete();}}
 }
 async function checkUpload(id:string){const item=state.items.find(item=>item.id===id);if(!alive||busy()||item?.phase!=='uncertain'||!item.saved)return;operation?.abort();const request=operation=new AbortController();state.checking=true;changed();try{await confirm(item,request);}catch(error){if(!active(request)||failure(error))return;item.message='Couldn’t check this file yet. The upload remains unconfirmed.';}finally{if(active(request)){state.checking=false;changed();notifyUploadComplete();}}}
 async function retry(id:string){const item=state.items.find(item=>item.id===id);if(!alive||busy()||uncertain()||item?.phase!=='rejected')return;item.phase='selected';await run([item],true);}
 function removeLocal(id:string){if(!alive||busy())return;const item=state.items.find(item=>item.id===id);if(item?.phase==='uncertain')return;state.items=state.items.filter(item=>item.id!==id);changed();}
 async function confirmDeletion(request:AbortController){const file=state.deletion.file;if(!file)return;const value=await repository.inspect(file.id,request.signal);if(!active(request))return;if(value===null){state.deletion={phase:'idle',file:null,message:''};state.message='File deletion confirmed.';events.removed?.(file.id);}else{state.deletion.phase='uncertain';state.deletion.message='Deletion is not yet confirmed. Check the saved file before another change.';}}
 async function remove(file:WorkspaceFileIdentity){
  if(!alive||busy()||uncertain())return;operation?.abort();const request=operation=new AbortController();state.deletion={phase:'deleting',file:{...file},message:'Deleting file…'};changed();
  try{await repository.remove(file,request.signal);if(!active(request))return;await confirmDeletion(request);}catch(error){if(!active(request)||failure(error))return;state.deletion.phase=error instanceof FilesWriteError&&error.kind==='rejected'?'rejected':'uncertain';state.deletion.message=state.deletion.phase==='rejected'?'The file was not deleted. Refresh its saved state before trying again.':'The deletion may have reached the service. Check saved state before another change.';}finally{if(active(request))changed();}
 }
 async function checkDeletion(){if(!alive||busy()||state.deletion.phase!=='uncertain')return;operation?.abort();const request=operation=new AbortController();state.checking=true;changed();try{await confirmDeletion(request);}catch(error){if(!active(request)||failure(error))return;state.deletion.message='Couldn’t check the file yet. Deletion remains unconfirmed.';}finally{if(active(request)){state.checking=false;changed();}}}
 function clear(){if(!alive||busy())return false;operation?.abort();state.items=[];state.deletion={phase:'idle',file:null,message:''};state.message='';changed();return true;}
 return{state,loadPolicy,select,start:(allowCollisions=false)=>run(state.items.filter(item=>item.phase==='selected'),allowCollisions),retry,removeLocal,checkUpload,remove,checkDeletion,clear,retire,get busy(){return busy();},get uncertain(){return uncertain();},get requiresLeaveGuard(){return busy()||uncertain()||state.items.some(item=>item.phase!=='saved');},get hasCollisions(){return state.items.some(item=>item.phase==='selected'&&item.collision);}};
}
export type WorkspaceFileMutations=ReturnType<typeof createWorkspaceFileMutations>;
