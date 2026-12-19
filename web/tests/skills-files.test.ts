import { test } from 'node:test';
import assert from 'node:assert/strict';
import { skillsFilePathError, skillsRemovedFiles } from '../src/lib/skills-files.ts';

test('bundle paths reject the source structural hazards and own-key duplicates without broader filename restrictions',()=>{
 const files=Object.fromEntries([['references/guide.md','saved'],['__proto__','safe']]);
 for(const [path,error]of[['  ','Enter a file path.'],['/private.txt','Path must be relative (no leading slash).'],['a/../b','Path may not contain a “..” segment.'],['a\\b','Use forward slashes, not backslashes.'],[' references/guide.md ','A file with this path already exists.'],['__proto__','A file with this path already exists.']])assert.equal(skillsFilePathError(path!,files),error);
 for(const path of ['references/new.txt','.hidden/guide.md','資料/guide.md','toString'])assert.equal(skillsFilePathError(path,files),'');
 assert.equal(files['references/guide.md'],'saved');
});

test('removed-file intents are baseline paths absent from the draft, independent of edits and newly added files',()=>{
 const baseline={'a.md':'saved','b.md':'saved'},draft={'a.md':'edited','c.md':'new'};
 assert.deepEqual(skillsRemovedFiles(baseline,draft),['b.md']);assert.deepEqual(baseline,{'a.md':'saved','b.md':'saved'});assert.deepEqual(skillsRemovedFiles(baseline,baseline),[]);
});
