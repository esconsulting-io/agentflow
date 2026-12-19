import{test}from'node:test';
import assert from'node:assert/strict';
import{createSkillsAuthoringActions}from'../src/lib/skills-authoring-actions.ts';
import{skillsAuthoringForm,SkillsArtifactWriteError}from'../src/lib/skills-authoring.ts';
import type{SkillsAuthoringArtifact,SkillsAuthoringContent,SkillsAuthoringHost}from'../src/lib/skills-authoring.ts';
import{SkillsSaveError}from'../src/lib/skills-save.ts';
import type{SkillsDetail}from'../src/lib/skills.ts';
const content:SkillsAuthoringContent={name:'appointment-planning',description:'Saved',body:'# Steps',tags:['first'],required_tools:['schedule_appointment'],files:{'refs/a.md':'\n"raw" \\text\n'}};
function fixture(){
 const occurrence={artifactId:'draft-A',version:4,type:'draft_skill' as const,attemptId:'attempt-A',occurrenceId:'occurrence-A'},calls:string[]=[],confirmIds:(string|null)[]=[];
 let stored:SkillsAuthoringArtifact={id:'draft-A',version:4,type:'draft_skill',content:structuredClone(content),state:{},editable:true,persistable:true},artifact=structuredClone(stored),form=skillsAuthoringForm(content),dirty=false,revision=0,skill:SkillsDetail|null=null;
 const api={beforeSave:async()=>{},beforeCreate:async()=>{},loseCreate:false,rejectMarkers:0};
 const owner:SkillsAuthoringHost={key:'original-A',startNewConversation:async()=>'',send:async()=>({conversationId:'',text:'',occurrences:[]}),read:async()=>structuredClone(stored),actions:{
  async save(snapshot,value){calls.push('save');assert.equal(snapshot.version,stored.version);await api.beforeSave();stored={...stored,version:stored.version+1,content:structuredClone(value)};return structuredClone(stored);},
  async create(value){calls.push('create');await api.beforeCreate();skill={id:'skill-C',...structuredClone(value),source:'User',available:true,revision:1,files:Object.entries(value.files).map(([path,text])=>({path,size:text.length}))};if(api.loseCreate)throw new SkillsSaveError('Response lost',null,'unknown');return structuredClone(skill);},
  async confirmSkill(id,name){calls.push('confirm');confirmIds.push(id);assert.equal(name,'appointment-planning');if(!skill)throw Error('Missing skill');return{detail:structuredClone(skill),files:structuredClone(content.files)};},
  async record(snapshot,id){calls.push('marker');assert.equal(snapshot.version,stored.version);if(api.rejectMarkers-->0)throw new SkillsArtifactWriteError('Rejected marker','rejected');stored={...stored,version:stored.version+1,state:{created:true,skill_id:id}};return structuredClone(stored);},
  async returnToSkills(receipt){calls.push('return');assert.equal(receipt.id,'skill-C');},
 }};
 let currentOwner=owner;
 const controller=createSkillsAuthoringActions({host:()=>currentOwner,occurrence:()=>occurrence,artifact:()=>artifact,form:()=>form,dirty:()=>dirty,revision:()=>revision,accepted(value,atRevision){artifact=value;if(revision===atRevision)dirty=false;},reload(value){artifact=value;form=skillsAuthoringForm(value.content);revision++;dirty=false;}});
 return{api,calls,confirmIds,controller,owner,get dirty(){return dirty;},get form(){return form;},get stored(){return stored;},change(description:string){form={...form,description};revision++;dirty=true;controller.changed();},retire(){currentOwner={...owner,key:'new-B'};controller.reset();}};
}
test('Authoring creation flushes the exact dirty artifact before create, confirms independent skill/files, records marker and returns without assignment',async()=>{
 const api=fixture();api.change('Prepared content');await api.controller.create();assert.deepEqual(api.calls,['save','create','confirm','marker','return']);assert.equal(api.stored.content.description,'Prepared content');assert.deepEqual(api.stored.state,{created:true,skill_id:'skill-C'});assert.equal(api.dirty,false);api.controller.dispose();
});
test('Only the matching local revision becomes clean after a delayed artifact save; newer typing survives and persists separately',async()=>{
 const api=fixture();let release!:()=>void;api.api.beforeSave=()=>new Promise<void>(resolve=>{release=resolve;});api.change('First revision');const first=api.controller.save();await Promise.resolve();api.change('Newer typing');release();await first;assert.equal(api.form.description,'Newer typing');assert.equal(api.stored.content.description,'First revision');assert.equal(api.dirty,true);api.api.beforeSave=async()=>{};await api.controller.save();assert.equal(api.dirty,false);assert.equal(api.stored.content.description,'Newer typing');assert.equal(api.calls.filter(call=>call==='create').length,0);api.controller.dispose();
});
test('Lost create response reconciles by original canonical name and marker retry never creates a second skill',async()=>{
 const api=fixture();api.api.loseCreate=true;api.api.rejectMarkers=1;await api.controller.create();assert.equal(api.controller.phase.value,'create-unknown');assert.equal(api.controller.fieldsLocked.value,true);await api.controller.finish();assert.equal(api.controller.phase.value,'marker-error');assert.equal(api.controller.knownId.value,'skill-C');await api.controller.finish();assert.equal(api.calls.filter(call=>call==='create').length,1);assert.equal(api.calls.filter(call=>call==='marker').length,2);assert.equal(api.calls.filter(call=>call==='return').length,1);assert.deepEqual(api.confirmIds,[null,'skill-C']);api.controller.dispose();
});
test('Retiring an original request after create begins prevents later marker/return stages and cannot mutate the replacement editor',async()=>{
 const api=fixture();let release!:()=>void;api.api.beforeCreate=()=>new Promise<void>(resolve=>{release=resolve;});const pending=api.controller.create();for(let i=0;i<8&&!release;i++)await Promise.resolve();assert.ok(release);api.retire();release();await pending;assert.deepEqual(api.calls,['create']);assert.equal(api.controller.phase.value,'idle');assert.equal(api.controller.knownId.value,null);assert.equal(api.controller.blocked.value,false);api.controller.dispose();
});
