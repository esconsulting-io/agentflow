import{test}from'node:test';
import assert from'node:assert/strict';
import{skillsSaveIntent,skillsSavedMatches,SkillsSaveError}from'../src/lib/skills-save.ts';
import{skillsDraft}from'../src/lib/skills-draft.ts';
import{createDemoSkillsRepository}from'../src/lib/demo-skills-repository.ts';
import{defaultDemoContext}from'../src/lib/demo-scope-directory.ts';
import type{SkillsDetail}from'../src/lib/skills.ts';
const baseline=skillsDraft({name:'example',description:'Saved',body:'# Saved',tags:['old'],files:{'keep.md':'old','remove.md':'old'},required_tools:['schedule_appointment']});
const model=()=>({mode:'edit' as const,ownerId:'A',contextKey:'trusted-context',revision:7,baseline:structuredClone(baseline),draft:structuredClone(baseline)});

test('save intent captures immutable original identity/revision, raw files, explicit removals and unchanged required tools',()=>{
 const editor=model();editor.draft.name='attempted-rename';editor.draft.tagsText=' first, , first, second ';editor.draft.body='\n"raw" \\body\n';editor.draft.files={'keep.md':'new'};
 const intent=skillsSaveIntent(editor);editor.draft.files['keep.md']='later';editor.draft.body='later';
 assert.equal(intent.targetId,'A');assert.equal(intent.contextKey,'trusted-context');assert.equal(intent.canonicalName,'example');assert.equal(Object.hasOwn(intent.payload,'name'),false);assert.equal(intent.payload.expected_revision,7);assert.deepEqual(intent.payload.delete_files,['remove.md']);assert.deepEqual(intent.payload.tags,['first','first','second']);assert.deepEqual(intent.payload.required_tools,['schedule_appointment']);assert.equal(intent.payload.files['keep.md'],'new');assert.equal(intent.payload.body,'\n"raw" \\body\n');
 assert.throws(()=>skillsSaveIntent({...editor,draft:{...editor.draft,files:{'/bad.txt':''}}}),/Path must be relative/);
 const creation=skillsSaveIntent({...model(),mode:'create',ownerId:null,revision:null,draft:{...baseline,name:'  new-example  '}});assert.equal(creation.payload.name,'new-example');assert.equal(Object.hasOwn(creation.payload,'expected_revision'),false);
});

test('confirmation requires independent identity, metadata and whole file contents, including actual removed-file absence',()=>{
 const editor=model();editor.draft.files={'keep.md':'new'};const intent=skillsSaveIntent(editor);
 const detail:SkillsDetail={id:'A',name:'example',description:'Saved',body:'# Saved',source:'User',available:true,tags:['old'],required_tools:['schedule_appointment'],revision:8,files:[{path:'keep.md',size:3}]};
 assert.equal(skillsSavedMatches(detail,{'keep.md':'new'},intent),true);
 assert.equal(skillsSavedMatches({...detail,id:'B'},{'keep.md':'new'},intent),false);
 assert.equal(skillsSavedMatches({...detail,description:'other'},{'keep.md':'new'},intent),false);
 assert.equal(skillsSavedMatches({...detail,required_tools:[]},{'keep.md':'new'},intent),false);
 assert.equal(skillsSavedMatches(detail,{'keep.md':'old'},intent),false);
 assert.equal(skillsSavedMatches({...detail,files:[...detail.files,{path:'remove.md',size:3}]},{'keep.md':'new'},intent),false);
 assert.equal(skillsSavedMatches(detail,{'keep.md':'new','unexpected.md':'extra'},intent),false);
});

test('save transport distinguishes rejected conflict from server/network uncertainty and malformed accepted identity',async t=>{
 let response=()=>Promise.resolve(new Response('{}',{status:409}));t.mock.method(globalThis,'fetch',()=>response());const repo=createDemoSkillsRepository(defaultDemoContext),payload=skillsSaveIntent(model()).payload;
 await assert.rejects(repo.update('A',payload,new AbortController().signal),error=>error instanceof SkillsSaveError&&error.status===409&&error.outcome==='rejected');
 response=()=>Promise.resolve(new Response('{}',{status:503}));await assert.rejects(repo.update('A',payload,new AbortController().signal),error=>error instanceof SkillsSaveError&&error.outcome==='unknown');
 response=()=>Promise.reject(new TypeError('connection lost'));await assert.rejects(repo.create({...payload,name:'new'},new AbortController().signal),error=>error instanceof SkillsSaveError&&error.outcome==='unknown');
 response=()=>Promise.resolve(new Response(JSON.stringify({detail:{id:'B',name:'example',description:'Saved',body:'# Saved',tags:['old'],files:[],required_tools:['schedule_appointment'],source:'User',available:true,revision:8}})));await assert.rejects(repo.update('A',payload,new AbortController().signal),error=>error instanceof SkillsSaveError&&error.outcome==='unknown');
});
