import { test } from 'node:test';
import assert from 'node:assert/strict';
import { prepareSkillsDraft, skillsDraft, skillsDraftDirty, skillsDraftTags, skillsNameValid } from '../src/lib/skills-draft.ts';
import type { SkillsDetail } from '../src/lib/skills.ts';
const detail: SkillsDetail={id:'A',name:'example',description:'Saved',body:'# Raw',source:'User',available:true,tags:['one','one'],files:[{path:'a.md',size:1},{path:'b.md',size:1}],revision:7,required_tools:['schedule_appointment']};

test('draft cloning, exact text, tag serialization and manual reversion preserve the confirmed baseline',()=>{
 const baseline=skillsDraft({name:'example',description:'Saved',body:'# Raw',tags:['one'],files:{'a.md':'first','b.md':'second'},required_tools:['schedule_appointment']});
 const draft=structuredClone(baseline);draft.files={'b.md':'second','a.md':'first'};assert.equal(skillsDraftDirty(draft,baseline),false);
 draft.body='\n"quotes" and \\slashes\n';draft.tagsText=' first, , first, second ';assert.equal(skillsDraftDirty(draft,baseline),true);assert.deepEqual(skillsDraftTags(draft),['first','first','second']);assert.equal(baseline.body,'# Raw');
 assert.equal(skillsDraftDirty(structuredClone(baseline),baseline),false);assert.equal(skillsNameValid('  example-2  '),true);assert.equal(skillsNameValid('two--hyphens'),false);
});

test('editor preparation waits for the whole bundle and rejects failures or aborted reads without a partial draft',async()=>{
 let release!:(content:string)=>void;const pending=new Promise<string>(resolve=>{release=resolve;});let complete=false;
 const work=prepareSkillsDraft(detail,(path)=>path==='a.md'?Promise.resolve('\r\nfirst'):pending,new AbortController().signal).then(draft=>{complete=true;return draft;});
 await Promise.resolve();assert.equal(complete,false);release('second');const draft=await work;assert.deepEqual(draft.files,{'a.md':'\r\nfirst','b.md':'second'});assert.deepEqual(draft.required_tools,['schedule_appointment']);
 await assert.rejects(prepareSkillsDraft(detail,path=>path==='a.md'?Promise.resolve('first'):Promise.reject(new Error('file failed')),new AbortController().signal),/file failed/);
 const abort=new AbortController();await assert.rejects(prepareSkillsDraft(detail,async()=>{abort.abort();return 'late';},abort.signal),{name:'AbortError'});
});
