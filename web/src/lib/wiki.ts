import { legacyCopy } from './standalone-access.ts';
export interface WikiPage {path:string;content:string;created_at:string;updated_at:string}
export interface WikiRow {key:string;path:string;updated_at:string|null;snippet?:string}
export interface WikiCatalog {entries:WikiRow[];nextCursor:string|null}
export interface WikiRepository {
 readonly key:string;
 list(query:string,cursor:string|null,signal:AbortSignal):Promise<WikiCatalog>;
 read(path:string,signal:AbortSignal):Promise<WikiPage|null>;
 save(before:WikiPage|null,draft:{path:string;content:string},signal:AbortSignal):Promise<void>;
 remove(page:WikiPage,signal:AbortSignal):Promise<void>;
 retire():void;
}
export class WikiSessionChangedError extends Error {constructor(reason:'session-ended'|'scope-required'='session-ended',legacy=false){super(reason==='scope-required'?(legacy?legacyCopy.wiki:'Use Switch scope to select a scope for your personal Wiki.'):'The original Wiki session ended. Reopen the workspace.');}}
export class WikiWriteError extends Error {readonly kind:'rejected'|'conflict'|'uncertain';constructor(kind:'rejected'|'conflict'|'uncertain'){super(kind);this.kind=kind;}}
type Attempt={kind:'save';path:string;content:string}|{kind:'delete';path:string};
export function createWikiEditor(repository:WikiRepository,changed:()=>void){
 const state={phase:'idle' as 'idle'|'loading'|'view'|'edit'|'saving'|'uncertain'|'conflict'|'error'|'retired',baseline:null as WikiPage|null,draft:{path:'',content:''},message:'',checking:false};
 let alive=true,request:AbortController|null=null,attempt:Attempt|null=null;
 const busy=()=>state.phase==='loading'||state.phase==='saving'||state.checking;
 const dirty=()=>['edit','conflict','saving','uncertain'].includes(state.phase)&&(state.baseline?state.draft.content!==state.baseline.content:Boolean(state.draft.path||state.draft.content));
 const notify=()=>changed();
 const current=(operation:AbortController)=>alive&&request===operation&&!operation.signal.aborted;
 function retire(reason?:WikiSessionChangedError){alive=false;request?.abort();attempt=null;state.phase='retired';state.baseline=null;state.draft={path:'',content:''};state.message=reason?.message??new WikiSessionChangedError().message;state.checking=false;notify();}
 function failure(error:unknown){if(error instanceof WikiSessionChangedError){retire(error);return true;}return false;}
 function accepted(page:WikiPage){attempt=null;state.baseline={...page};state.draft={path:page.path,content:page.content};state.phase='view';state.message='Saved page confirmed.';}
 function clear(){if(state.phase==='saving'||state.checking||attempt||!alive)return false;request?.abort();state.baseline=null;state.draft={path:'',content:''};state.phase='idle';state.message='';notify();return true;}
 async function open(path:string){
  if(!alive||state.phase==='saving'||attempt)return;
  request?.abort();const operation=request=new AbortController();state.phase='loading';state.baseline=null;state.draft={path,content:''};state.message='';notify();
  try{const page=await repository.read(path,operation.signal);if(!current(operation))return;if(page){accepted(page);state.message='';}else{state.phase='error';state.message='This Wiki page is unavailable.';}}
  catch(error){if(!current(operation)||failure(error))return;state.phase='error';state.message='Couldn’t load this Wiki page. Try again.';}
  finally{if(current(operation))notify();}
 }
 function create(){if(!clear())return;state.phase='edit';notify();}
 function edit(){if(!alive||busy()||!state.baseline||attempt)return;state.draft={path:state.baseline.path,content:state.baseline.content};state.phase='edit';state.message='';notify();}
 function change(field:'path'|'content',value:string){if(!alive||busy()||attempt||!['edit','conflict'].includes(state.phase)||field==='path'&&state.baseline)return;state.draft={...state.draft,[field]:value};notify();}
 function discard(keepEditing=false){if(!alive||busy()||attempt)return false;if(state.baseline){state.draft={path:state.baseline.path,content:state.baseline.content};state.phase=keepEditing?'edit':'view';state.message='';notify();return true;}return clear();}
 async function confirm(operation:AbortController){
  const pending=attempt;if(!pending)return;
  const page=await repository.read(pending.path,operation.signal);if(!current(operation)||attempt!==pending)return;
  if(pending.kind==='save'&&page?.content===pending.content){accepted(page);return;}
  if(pending.kind==='delete'&&page===null){attempt=null;state.baseline=null;state.draft={path:'',content:''};state.phase='idle';state.message='Page deletion confirmed.';return;}
  state.phase='uncertain';state.message=pending.kind==='save'?'The saved page is not yet confirmed. Check its saved state before another change.':'Deletion is not yet confirmed. Check the page before trying another change.';
 }
 async function recoverConflict(operation:AbortController,kind:'save'|'delete'){
  const page=await repository.read(state.draft.path,operation.signal);if(!current(operation))return;
  state.baseline=page?{...page}:null;
  if(kind==='delete'&&page){state.draft={path:page.path,content:page.content};state.phase='view';state.message='This page changed before deletion. Review it before deleting again.';}
  else{state.phase='conflict';state.message=page?'This page changed. Review its current saved content before using your edits.':'This page no longer exists. Your draft is retained; do not recreate it without reviewing its path.';}
 }
 async function mutate(kind:'save'|'delete'){
  if(!alive||busy()||attempt||state.phase==='conflict')return;
  const before=state.baseline?{...state.baseline}:null,draft={...state.draft};
  if(kind==='delete'&&!before)return;
  if(kind==='save'&&(!draft.path.trim()||!draft.content.trim())){state.message='Enter a page path and content.';notify();return;}
  if(kind==='save'&&before&&draft.content===before.content){state.phase='view';notify();return;}
  request?.abort();const operation=request=new AbortController();attempt=kind==='save'?{kind,path:draft.path,content:draft.content}:{kind,path:before!.path};state.phase='saving';state.message='';notify();
  try{if(kind==='save')await repository.save(before,draft,operation.signal);else await repository.remove(before!,operation.signal);if(!current(operation))return;await confirm(operation);}
  catch(error){
   if(!current(operation)||failure(error))return;
   if(error instanceof WikiWriteError&&error.kind!=='uncertain'){
    attempt=null;
    if(error.kind==='conflict'){
     try{await recoverConflict(operation,kind);}catch(readError){if(!current(operation)||failure(readError))return;state.baseline=null;state.phase='conflict';state.message='The page changed, but its current saved state could not be loaded. Reload it before saving.';}
    }else{state.phase=kind==='save'?'edit':'view';state.message='The change was rejected. Your saved page and draft remain available.';}
   }else{state.phase='uncertain';state.message='The change may have reached the service. Check saved state before another change.';}
  }finally{if(current(operation))notify();}
 }
 async function check(){
  if(!alive||!attempt||busy())return;request?.abort();const operation=request=new AbortController();state.checking=true;notify();
  try{await confirm(operation);}catch(error){if(!current(operation)||failure(error))return;state.message='Couldn’t check the page yet. The previous change remains unconfirmed.';}
  finally{if(current(operation)){state.checking=false;notify();}}
 }
 function useEdits(){if(state.phase!=='conflict'||!state.baseline||!alive)return;state.phase='edit';return mutate('save');}
 return{state,open,create,edit,change,discard,clear,check,useEdits,retire,save:()=>mutate('save'),remove:()=>mutate('delete'),get dirty(){return dirty();},get busy(){return busy();},get unresolved(){return Boolean(attempt);},get requiresLeaveGuard(){return dirty()||state.phase==='saving'||state.checking||Boolean(attempt);}};
}
