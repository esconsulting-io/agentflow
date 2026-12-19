import{test}from'node:test';
import assert from'node:assert/strict';
import{addSkillsAuthoringFile,renameSkillsAuthoringFile}from'../src/lib/skills-authoring-files.ts';
test('Authoring file operations choose the next unused source default and preserve raw contents through guarded renames',()=>{
 const files={'references/new-file.md':'\n"raw" \\text\n','references/new-file-2.md':'second'};const added=addSkillsAuthoringFile(files);assert.equal(added.path,'references/new-file-3.md');assert.equal(added.files[added.path],'');assert.equal(Object.keys(files).length,2);
 for(const next of['','  ','references/new-file.md','references/new-file-2.md'])assert.equal(renameSkillsAuthoringFile(files,'references/new-file.md',next),files);
 const renamed=renameSkillsAuthoringFile(files,'references/new-file.md','refs/moved.md');assert.equal(renamed['refs/moved.md'],'\n"raw" \\text\n');assert.equal(Object.hasOwn(renamed,'references/new-file.md'),false);assert.equal(files['references/new-file.md'],'\n"raw" \\text\n');const literal=renameSkillsAuthoringFile(files,'references/new-file.md','__proto__');assert.equal(Object.hasOwn(literal,'__proto__'),true);assert.equal(literal['__proto__'],'\n"raw" \\text\n');
});
