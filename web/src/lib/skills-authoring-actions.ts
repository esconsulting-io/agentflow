import{computed,ref}from'vue';
import{skillsAuthoringContent,skillsAuthoringValidation,SkillsArtifactWriteError}from'./skills-authoring.ts';
import type{SkillsAuthoringArtifact,SkillsAuthoringContent,SkillsAuthoringForm,SkillsAuthoringHost,SkillsAuthoringOccurrence}from'./skills-authoring.ts';
import{skillsSavedMatches,SkillsSaveError}from'./skills-save.ts';
interface EditorHost{host():SkillsAuthoringHost;occurrence():SkillsAuthoringOccurrence;artifact():SkillsAuthoringArtifact|null;form():SkillsAuthoringForm|null;dirty():boolean;revision():number;accepted(artifact:SkillsAuthoringArtifact,revision:number):void;reload(artifact:SkillsAuthoringArtifact):void}
type Phase='idle'|'saving'|'save-error'|'save-unknown'|'creating'|'create-error'|'create-unknown'|'recording'|'marker-error'|'returning'|'return-error'|'checking';
const fingerprint=(value:SkillsAuthoringContent)=>JSON.stringify([value.name,value.description,value.body,value.tags,value.required_tools,Object.entries(value.files).sort(([a],[b])=>a.localeCompare(b))]);
export function createSkillsAuthoringActions(editor:EditorHost){
 const phase=ref<Phase>('idle'),error=ref(''),status=ref(''),executing=ref(false),knownId=ref<string|null>(null),skillConfirmed=ref(false);
 let alive=true,generation=0,timer:ReturnType<typeof setTimeout>|undefined,pendingSave:Promise<boolean>|null=null;
 const requests=new Set<AbortController>();
 let uncertainSave:{owner:SkillsAuthoringHost;occurrence:SkillsAuthoringOccurrence;content:SkillsAuthoringContent;revision:number}|null=null;
 let creation:{owner:SkillsAuthoringHost;occurrence:SkillsAuthoringOccurrence;content:SkillsAuthoringContent;revision:number;artifact:SkillsAuthoringArtifact;marker:boolean}|null=null;
 const unknown=computed(()=>['save-unknown','create-unknown','marker-error'].includes(phase.value));
 const blocked=computed(()=>phase.value!=='returning'&&Boolean(executing.value||pendingSave||unknown.value||phase.value==='checking'));
 const fieldsLocked=computed(()=>executing.value||unknown.value||Boolean(knownId.value)||phase.value==='checking');
 const terminal=(artifact:SkillsAuthoringArtifact|null)=>Boolean(artifact&&(!artifact.editable||artifact.state.created===true||typeof artifact.state.skill_id==='string'||artifact.state.discarded===true));
 function task(owner=editor.host(),occurrence=editor.occurrence()){
  const token=new AbortController(),sequence=generation;requests.add(token);
  return{owner,occurrence,signal:token.signal,valid:()=>alive&&generation===sequence&&!token.signal.aborted&&editor.host()===owner&&editor.occurrence().artifactId===occurrence.artifactId&&editor.occurrence().occurrenceId===occurrence.occurrenceId,done:()=>requests.delete(token)};
 }
 function stopTimer(){if(timer!==undefined)clearTimeout(timer);timer=undefined;}
 function changed(){stopTimer();if(!executing.value&&!unknown.value){error.value='';phase.value=pendingSave?'saving':'idle';}status.value='Unsaved changes';schedule();}
 function schedule(){stopTimer();const artifact=editor.artifact();if(!alive||!artifact?.persistable||terminal(artifact)||!editor.dirty()||fieldsLocked.value||pendingSave||phase.value==='save-error')return;timer=setTimeout(()=>{timer=undefined;void save();},600);}
 async function save():Promise<boolean>{
  stopTimer();if(pendingSave){if(!await pendingSave)return false;if(editor.dirty())return save();return true;}
  const artifact=editor.artifact(),form=editor.form(),owner=editor.host();if(!artifact||!form||!artifact.persistable||terminal(artifact)||!editor.dirty())return true;
  if(!owner.actions){phase.value='save-error';error.value='Couldn’t save skill draft. Your changes are retained.';return false;}
  const content=structuredClone(skillsAuthoringContent(form)),revision=editor.revision(),operation=task(owner),snapshot=structuredClone(artifact);
  phase.value='saving';status.value='Saving draft…';error.value='';
  pendingSave=(async()=>{try{
   const accepted=await owner.actions!.save(snapshot,content,operation.signal);if(!operation.valid())return false;
   const saved=await owner.read(operation.occurrence,operation.signal);if(!operation.valid())return false;
   if(saved.version<accepted.version||fingerprint(saved.content)!==fingerprint(content))throw new SkillsArtifactWriteError('Saved draft differs.','unknown');
   editor.accepted(saved,revision);uncertainSave=null;phase.value='idle';status.value=editor.dirty()?'Unsaved changes':'Saved';return true;
  }catch(cause){if(operation.valid()){const uncertain=!(cause instanceof SkillsArtifactWriteError)||cause.outcome==='unknown';phase.value=uncertain?'save-unknown':'save-error';if(uncertain)uncertainSave={owner,occurrence:operation.occurrence,content,revision};error.value='Couldn’t save skill draft. Your changes are retained.';status.value='';}return false;
  }finally{operation.done();if(operation.valid()){pendingSave=null;if(!executing.value&&phase.value==='idle')schedule();}}})();return pendingSave;
 }
 async function checkDraft(){
  const pending=uncertainSave;if(!pending||phase.value==='checking')return;const operation=task(pending.owner,pending.occurrence);phase.value='checking';error.value='';
  try{const saved=await operation.owner.read(operation.occurrence,operation.signal);if(!operation.valid())return;if(fingerprint(saved.content)!==fingerprint(pending.content))throw new Error('Saved draft differs.');editor.accepted(saved,pending.revision);uncertainSave=null;phase.value='idle';status.value=editor.dirty()?'Unsaved changes':'Saved';schedule();}
  catch{if(operation.valid()){phase.value='save-unknown';error.value='Saved draft could not be confirmed. Reload current values to replace local changes.';}}finally{operation.done();}
 }
 async function reload(){if(executing.value||knownId.value)return;const operation=task();phase.value='checking';try{const saved=await operation.owner.read(operation.occurrence,operation.signal);if(operation.valid()){editor.reload(saved);uncertainSave=null;phase.value='idle';error.value='';status.value='Saved';}}catch{if(operation.valid()){phase.value='save-unknown';error.value='Couldn’t load current skill draft.';}}finally{operation.done();}}
 function matches(detail:Awaited<ReturnType<NonNullable<SkillsAuthoringHost['actions']>['confirmSkill']>>['detail'],files:Record<string,string>,intent:NonNullable<typeof creation>){return skillsSavedMatches(detail,files,{operation:'create',contextKey:intent.owner.key,targetId:null,canonicalName:intent.content.name,revision:null,payload:intent.content});}
 async function finish(){
  const intent=creation;if(!intent||executing.value)return;executing.value=true;error.value='';const operation=task(intent.owner,intent.occurrence);
  try{
   phase.value='checking';status.value='Checking created skill…';const saved=await intent.owner.actions!.confirmSkill(knownId.value,intent.content.name,operation.signal);if(!operation.valid())return;
   if(!matches(saved.detail,saved.files,intent))throw new Error('Saved skill differs.');knownId.value=saved.detail.id;skillConfirmed.value=true;
   intent.artifact=await intent.owner.read(intent.occurrence,operation.signal);if(!operation.valid())return;
   if(intent.artifact.state.created===true&&intent.artifact.state.skill_id===knownId.value)intent.marker=true;
   if(!intent.marker){phase.value='recording';status.value='Finishing creation…';const accepted=await intent.owner.actions!.record(intent.artifact,knownId.value,operation.signal);if(!operation.valid())return;intent.artifact=await intent.owner.read(intent.occurrence,operation.signal);if(!operation.valid())return;if(intent.artifact.version<accepted.version||intent.artifact.state.created!==true||intent.artifact.state.skill_id!==knownId.value)throw new Error('Marker not confirmed.');intent.marker=true;}
   editor.accepted(intent.artifact,intent.revision);phase.value='returning';status.value='Returning to Skills…';
   await intent.owner.actions!.returnToSkills({id:knownId.value,name:saved.detail.name},operation.signal);
   if(operation.valid()){phase.value='idle';status.value='Created';}
  }catch{if(operation.valid()){phase.value=skillConfirmed.value?(intent.marker?'return-error':'marker-error'):'create-unknown';error.value=skillConfirmed.value?'Skill created. Finish creation to confirm its marker and return to Skills.':'Skill creation could not be confirmed. Check created skill before trying again.';status.value='';}}
  finally{operation.done();if(operation.valid())executing.value=false;}
 }
 async function create(){
  const form=editor.form(),artifact=editor.artifact(),owner=editor.host();if(!form||!artifact||executing.value||unknown.value||terminal(artifact)||knownId.value)return;
  const validation=skillsAuthoringValidation(form);if(validation){error.value=validation;return;}if(!artifact.persistable){error.value='This inline skill preview cannot be created until it is saved as an artifact.';return;}if(!owner.actions?.create){error.value='This client cannot create skills.';return;}
  stopTimer();executing.value=true;error.value='';const content=structuredClone(skillsAuthoringContent(form)),revision=editor.revision(),operation=task(owner);
  try{
   if(!await save())return;if(!operation.valid())return;
   const current=await owner.read(operation.occurrence,operation.signal);if(!operation.valid())return;
   if(fingerprint(current.content)!==fingerprint(content)||current.state.discarded===true)throw new SkillsArtifactWriteError('The skill draft changed. Reload current values.','rejected');
   creation={owner,occurrence:structuredClone(operation.occurrence),content,revision,artifact:current,marker:false};
   if(typeof current.state.skill_id==='string'&&current.state.created===true){knownId.value=current.state.skill_id;creation.marker=true;}
   else{phase.value='creating';status.value='Creating skill…';if(!owner.actions.create)throw new SkillsSaveError('This client cannot create skills.',403);const result=await owner.actions.create(content,operation.signal);if(!operation.valid())return;knownId.value=result.id;}
  }catch(cause){if(operation.valid()){if(!creation||cause instanceof SkillsSaveError&&cause.outcome==='rejected'||cause instanceof SkillsArtifactWriteError&&cause.outcome==='rejected'){creation=null;phase.value='create-error';error.value='Unable to create skill. Your draft is retained.';}else{phase.value='create-unknown';error.value='Skill creation could not be confirmed. Check created skill before trying again.';}status.value='';}return;
  }finally{operation.done();if(operation.valid())executing.value=false;}
  if(operation.valid())await finish();
 }
 function reset(){generation++;stopTimer();for(const token of requests)token.abort();requests.clear();pendingSave=null;uncertainSave=null;creation=null;knownId.value=null;skillConfirmed.value=false;executing.value=false;phase.value='idle';error.value='';status.value='';}
 function dispose(){reset();alive=false;}
 return{phase,error,status,executing,knownId,unknown,blocked,fieldsLocked,changed,save,checkDraft,reload,create,finish,reset,dispose};
}
