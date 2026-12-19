import assert from 'node:assert/strict';
import test from 'node:test';
import {deleteJournal,editableModuleExport,parseToolkitExport,parseToolkitList,parseToolkitUninstall,reconcileDeletion,reconcileRename,removeModuleExport,renameJournal} from '../src/lib/tool-module-maintenance.ts';
import {parseToolSettings} from '../src/lib/tool-settings.ts';
import {createDemoToolsRepository} from '../src/lib/demo-tools-repository.ts';
test('export retirement skips nested bodies, typed returns, comments, strings and regex and preserves siblings',()=>{
 const first='/** @tool */\r\nexport async function first(value: {id: string}): {result: string} {\r\n const quote = "} not a body"; const regex = /[{}]/g; /* } */\r\n return {result: `brace } ${value.id}`};\r\n};\r\n';
 const sibling='/** @tool */\r\nexport function second() { return {ok: true}; }\r\n';
 assert.equal(removeModuleExport(first+sibling,'first'),sibling);
 assert.throws(()=>removeModuleExport(first,'first'),/last tool/);
 assert.throws(()=>removeModuleExport(sibling+sibling,'second'),/one named/);
 assert.throws(()=>removeModuleExport('export function bad() { "unterminated }','bad'),/Unclosed/);
 assert.equal(editableModuleExport({module_name:'module',sha256:null,source:'export const tool = () => 1;',tools:[{name:'tool',export_name:'tool'}]} as any,'tool'),null);
});
test('module boundary rejects ambiguous identities and mismatched readback or uninstall acknowledgement',()=>{
 const module={module_name:'customers',sha256:null,s3_key:null,tools:[{id:'tool-one',name:'lookup',export_name:'lookup',revision:1}]};
 assert.deepEqual(parseToolkitList([module]),[module]);assert.throws(()=>parseToolkitList([module,module]),/identity/);assert.throws(()=>parseToolkitList([{...module,tools:[{...module.tools[0],id:null}]}]),/identity/);
 assert.throws(()=>parseToolkitExport({module_name:'other',sha256:null,source:'',tools:[]},'customers'),/does not match/);
 assert.deepEqual(parseToolkitUninstall({module_name:'customers',removed_tools:['tool-one']},'customers'),{module_name:'customers',removed_tools:['tool-one']});
 assert.throws(()=>parseToolkitUninstall({module_name:'other',removed_tools:[]},'customers'),(error:any)=>error.status===202);
});
test('normalized toolkit settings retain independent assignment snapshots and reject malformed agents',()=>{
 const raw={id:'one',name:'lookup',source:'toolkit',agentId:'main',agents:[{id:'a',name:'Sales'}],revision:1,description:'',group:null,tags:[],enabled:true,requiresApproval:false};
 const parsed=parseToolSettings(raw);parsed.agents![0]!.name='Changed';assert.equal(raw.agents[0]!.name,'Sales');assert.throws(()=>parseToolSettings({...raw,agents:[{id:'',name:'No ID'}]}),/assigned agents/);
});
test('uncertain maintenance stays read-only when assignment readback is missing',async()=>{
 const tool=parseToolSettings({id:'one',name:'lookup',source:'toolkit',agentId:'main',agents:[{id:'a',name:'Sales'}],revision:1,description:'',group:null,tags:[],enabled:true,requiresApproval:false});
 const module={module_name:'customers',source:'export function lookup() {return 1;}',sha256:null,tools:[{name:'lookup',export_name:'lookup'}]} as any;
 const rename=renameJournal(module,tool,'renamed');rename.uncertain='a';const incomplete={...tool,id:'new',name:'renamed',agents:undefined};
 const repository={listToolkits:async()=>[{module_name:'customers',tools:[{id:'new',name:'renamed'}]}],exportToolkit:async()=>({...module,source:rename.draft.source}),retrieveTool:async()=>incomplete,list:async()=>[{id:'one'}]} as any;
 const context={key:'fixture',host:{}} as any,signal=new AbortController().signal;
 await assert.rejects(reconcileRename(rename,repository,context,'main',signal),/assignments could not be verified/);assert.equal(rename.uncertain,'a');
 const deletion=deleteJournal({...tool,source:'custom'},null);deletion.uncertain=true;
 await assert.rejects(reconcileDeletion(deletion,repository,context,signal),/assignments could not be verified/);assert.equal(deletion.uncertain,true);
});
test('default archived modules and uninstall remain independent across workspace contexts',async()=>{
 const repository=createDemoToolsRepository(),host={state:'ready',permissions:{manage:true,approval:true,execute:true},mainAgentId:'main'} as const;
 const a={key:'tenant-a',host},b={key:'tenant-b',host},signal=new AbortController().signal,draft={module_name:'customers',filename:'customers.ts',source:'/** @tool */\nexport function lookup() {return 1;}'};
 await repository.importToolkit(a,draft,'main',signal);await repository.importToolkit(b,{...draft,source:draft.source.replace('return 1','return 2')},'second',signal);
 const listed=await repository.listToolkits(a,signal),id=listed[0]!.tools[0]!.id;listed[0]!.tools[0]!.name='mutated copy';assert.equal((await repository.listToolkits(a,signal))[0]!.tools[0]!.name,'lookup');
 assert.equal((await repository.exportToolkit(a,'customers',signal)).source,draft.source);
 await repository.deleteAgentTool(a,'main',id,signal);assert.deepEqual((await repository.retrieveTool(a,'main',id,signal)).agents,[]);
 assert.deepEqual((await repository.uninstallToolkit(a,'customers',signal)).removed_tools,[id]);assert.deepEqual(await repository.listToolkits(a,signal),[]);await assert.rejects(repository.exportToolkit(a,'customers',signal),(error:any)=>error.status===404);
 assert.match((await repository.exportToolkit(b,'customers',signal)).source,/return 2/);assert.equal((await repository.retrieveTool(b,'second',id,signal)).agents![0]!.id,'second');
});
