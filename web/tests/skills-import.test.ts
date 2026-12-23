import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readSkillsImportFiles, parseSkillsImportPreview, demoSkillsImportPreview } from '../src/lib/skills-import.ts';

test('import preserves relative paths and raw contents, rejecting duplicates before reading', async () => {
  let reads=0;
  const file=(name:string,relative:string,content:string)=>({name,webkitRelativePath:relative,async text(){reads++;return content;}});
  assert.deepEqual(await readSkillsImportFiles([file('guide.md','references/guide.md','\r\n# Guide\n')]),{'references/guide.md':'\r\n# Guide\n'});
  await assert.rejects(readSkillsImportFiles([file('guide.md','','first'),file('guide.md','','second')]),/Duplicate file path: guide.md/);
  assert.equal(reads,1);
  await assert.rejects(readSkillsImportFiles([{name:'SKILL.md',webkitRelativePath:'',text:async()=>{throw new Error('device failure');}}]),/Unable to read the selected files/);
});

test('preview metadata is validated and cloned with required tools intact', () => {
  const value={name:'example',description:'',body:'# Raw',tags:['one','one'],files:{'ref.md':'raw'},required_tools:['schedule_appointment']};
  const result=parseSkillsImportPreview(value);value.required_tools[0]='changed';value.files['ref.md']='changed';
  assert.deepEqual(result.required_tools,['schedule_appointment']);assert.deepEqual(result.tags,['one','one']);assert.equal(result.files['ref.md'],'raw');
  assert.throws(()=>parseSkillsImportPreview({...value,files:{'ref.md':{}}}),/Invalid skill preview/);
  assert.throws(()=>parseSkillsImportPreview({...value,required_tools:[42]}),/Invalid skill preview/);
});

test('explicit demo parser retains raw body and support content without claiming backend validation', () => {
  const preview=demoSkillsImportPreview({'SKILL.md':'---\nname: example\ndescription: Example\ntags: [first, second]\nrequired_tools: [schedule_appointment]\n---\n# Steps\n','ref.md':'\r\n# Guide'});
  assert.equal(preview.body,'# Steps\n');assert.deepEqual(preview.required_tools,['schedule_appointment']);assert.equal(preview.files['ref.md'],'\r\n# Guide');
});

test('demo previews ordinary Markdown with editable metadata defaults', () => {
  const preview = demoSkillsImportPreview({'Meeting Notes.md': '# Recap\n\nKeep decisions.\n'});
  assert.deepEqual(preview, {name:'meeting-notes',description:'Recap',body:'# Recap\n\nKeep decisions.\n',tags:[],required_tools:[],files:{}});
  assert.equal(demoSkillsImportPreview({'SKILL.md':''}).name, 'skill');
});
