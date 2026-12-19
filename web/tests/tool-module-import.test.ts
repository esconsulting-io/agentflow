import assert from 'node:assert/strict';
import {test} from 'node:test';
import {TOOL_MODULE_MAX_BYTES,moduleNameFromFile,prepareToolModule,namedToolModule,moduleFingerprint,parseModulePreview,parseModuleImport} from '../src/lib/tool-module-import.ts';
import {createDemoToolsRepository} from '../src/lib/demo-tools-repository.ts';

test('module filenames derive bounded identifiers and reject paths and unsupported content',()=>{
 assert.equal(moduleNameFromFile('123 Customer.MTS'),'toolkit-123-customer');assert.equal(moduleNameFromFile('a'.repeat(100)+'.ts').length,63);
 for(const filename of ['../module.ts','/module.js','module.exe','.ts'])assert.throws(()=>moduleNameFromFile(filename));
 assert.throws(()=>prepareToolModule('module.ts','  '));
 const draft=prepareToolModule('module.ts','/** @tool */\r\nexport function lookup() {}');assert.match(draft.source,/@group Custom Tools\n/);
 const crlf=prepareToolModule('module.ts','/**\r\n * @tool\r\n */\r\nexport function lookup() {}');assert.match(crlf.source,/@group Custom Tools\r\n/);
});

test('name edits rewrite only the chosen export and change its validation identity',()=>{
 const source='/**\n * @tool\n * @name original\n * @group Customer data\n */\nexport function lookup() {}\n\n/**\n * @tool\n * @name sibling\n * @group Kept group\n */\nexport function other() {}';
 const draft=prepareToolModule('module.ts',source),rewritten=namedToolModule(draft,{lookup:'renamed_lookup'});
 assert.match(rewritten.source,/@name renamed_lookup/);assert.ok(rewritten.source.includes(source.slice(source.indexOf('/**',4))));assert.notEqual(moduleFingerprint(rewritten),moduleFingerprint(draft));assert.equal(draft.source,source);
 assert.throws(()=>namedToolModule(draft,{lookup:'bad name'}));assert.throws(()=>namedToolModule(draft,{missing:'valid_name'}));
});

test('module responses distinguish a valid empty result from malformed validation and import data',()=>{
 const preview={valid:true,module_name:'module',sha256:'a'.repeat(64),tools:[]};assert.deepEqual(parseModulePreview(preview),preview);
 assert.throws(()=>parseModulePreview({...preview,valid:false}));assert.throws(()=>parseModulePreview({...preview,tools:[{name:'incomplete'}]}));
 const imported={module_name:'module',sha256:'a'.repeat(64),s3_key:'preview/module',tools:[]};assert.deepEqual(parseModuleImport(imported),imported);assert.throws(()=>parseModuleImport({...imported,tools:[{name:'bad',tool_id:'id',export_name:'fn',revision:1,status:'invented'}]}));
});

test('a response for another module cannot validate or confirm the requested import',async()=>{
 const originalFetch=globalThis.fetch,host={state:'ready' as const,permissions:{manage:true,approval:true,execute:true},mainAgentId:'agent-main',operationsUrl:'/demo/tools/manage.json'},context={key:'A',host},repository=createDemoToolsRepository(),signal=new AbortController().signal,draft=prepareToolModule('requested.ts','export function lookup() {}');
 try {
  globalThis.fetch=async()=>Response.json({valid:true,module_name:'other',sha256:'a'.repeat(64),tools:[]});await assert.rejects(repository.validateToolkit(context,draft,signal),/does not match/);
  globalThis.fetch=async()=>Response.json({module_name:'other',sha256:'a'.repeat(64),s3_key:'preview/other',tools:[]});await assert.rejects(repository.importToolkit(context,draft,'agent-main',signal),error=>error instanceof Error&&error.message.includes('could not be verified')&&(error as Error&{status:number}).status===202);
 } finally { globalThis.fetch=originalFetch; }
});

test('demo module replacement retires absent exports and returns isolated context/read copies',async()=>{
 const originalFetch=globalThis.fetch;globalThis.fetch=async()=>new Response('[]',{headers:{'Content-Type':'application/json'}});
 try {
  const repository=createDemoToolsRepository(),signal=new AbortController().signal,host={state:'ready' as const,permissions:{manage:true,approval:true,execute:true},mainAgentId:'agent-main'},context={key:'A',host},other={key:'B',host};
  const first=prepareToolModule('module.ts','export function lookup() {}');const created=await repository.importToolkit(context,first,'agent-main',signal);assert.equal(created.tools[0]?.status,'created');
  const rows=await repository.list('tools',signal,{...host,contextKey:context.key});assert.equal(rows.length,1);rows[0]!.toolInfo!.inputSchema!.type='mutated';assert.equal((await repository.list('tools',signal,{...host,contextKey:context.key}))[0]?.toolInfo?.inputSchema?.type,'object');assert.deepEqual(await repository.list('tools',signal,{...host,contextKey:other.key}),[]);
  const revised=await repository.importToolkit(context,first,'agent-main',signal);assert.equal(revised.tools[0]?.status,'updated');assert.equal(revised.tools[0]?.revision,2);
  const replacement=prepareToolModule('module.ts','export function replacement() {}');const result=await repository.importToolkit(context,replacement,'agent-main',signal);assert.equal(result.tools[0]?.status,'created');assert.deepEqual((await repository.list('tools',signal,{...host,contextKey:context.key})).map(row=>row.toolInfo?.name),['replacement']);
  await repository.importToolkit(other,prepareToolModule('outside.ts','export function outside() {}'),'agent-other',signal);assert.deepEqual(await repository.list('tools',signal,{...host,contextKey:other.key,permissions:{...host.permissions,manage:false}}),[]);
 } finally { globalThis.fetch=originalFetch; }
});

test('module size limit measures UTF-8 bytes for uploaded and rewritten source',()=>{
 assert.equal(prepareToolModule('module.ts','x'.repeat(TOOL_MODULE_MAX_BYTES)).source.length,TOOL_MODULE_MAX_BYTES);
 assert.throws(()=>prepareToolModule('module.ts','x'.repeat(TOOL_MODULE_MAX_BYTES+1)),/500 KB/);
 assert.throws(()=>prepareToolModule('module.ts','é'.repeat(TOOL_MODULE_MAX_BYTES/2+1)),/500 KB/);
 const source='export function lookup() {}',draft=prepareToolModule('module.ts',source+' '.repeat(TOOL_MODULE_MAX_BYTES-source.length));
 assert.throws(()=>namedToolModule(draft,{lookup:'a_longer_name'}),/500 KB/);
});
