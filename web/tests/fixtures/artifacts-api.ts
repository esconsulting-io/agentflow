import {artifactTypeWire} from './sdk3-contract.ts';
export function artifactDeferred(){let resolve!:()=>void;const promise=new Promise<void>(done=>{resolve=done;});return{promise,resolve};}
export function artifactTypes(){return [
 {id:'type-system',name:'records_table',label:'Records table',description:'Inspect account records.',display_mode:'panel',origin:'system',available:true,body:'Use a table for related records.',icon:'table',default_status:'Draft',in_progress_status:'Generating',supports_streaming:true,actions:{open:'Open a record'},auto_open:'never',default_for_new_agent:false,registered_to_agent:null,render_spec:null,example_content:null},
 {id:'type-user',name:'quarterly_brief',label:'Quarterly brief',description:'Summarize renewal risks.',display_mode:'inline',origin:'user',available:true,body:'Summarize renewal risks in Markdown.',icon:'artifact',default_status:'Draft',in_progress_status:'Generating',supports_streaming:true,actions:{},auto_open:'never',default_for_new_agent:false,registered_to_agent:null,render_spec:null,example_content:null},
 {id:'type-disabled',name:'risk_report',label:'Risk report',description:'Review risks before renewal.',display_mode:'panel',origin:'tenant',available:false,body:'',icon:null,default_status:null,in_progress_status:null,supports_streaming:false,actions:{},auto_open:'never',default_for_new_agent:false,registered_to_agent:null,render_spec:null,example_content:null},
 {id:'type-fallback',name:'fallback_name',label:'  ',description:null,display_mode:null,origin:null,available:true,body:null,icon:null,default_status:null,in_progress_status:null,supports_streaming:null,actions:{},auto_open:'never',default_for_new_agent:false,registered_to_agent:null,render_spec:null,example_content:null},
 ].map(artifactTypeWire);}
export function artifactsApi(){return{
 host:{state:'ready',canManage:true,canCreate:true,canSetAvailability:true,tenantId:'tenant-A',mainAgentId:'main-A'},
 types:artifactTypes() as Record<string,unknown>[],
 calls:[] as {view:string;method:string;body:unknown;url:URL}[],
 commands:[] as Record<string,unknown>[],overrides:new Map<string,boolean>(),afterWriteError:false,
 failures:new Map<string,number>(),malformed:new Set<string>(),
 beforeRead:async(_view:string,_url:URL)=>{},
 afterRead:async(_view:string,_url:URL)=>{},
 beforeWrite:async(_body:Record<string,unknown>)=>{},
 read(view:string,url:URL):unknown{const context=url.searchParams.get('context')??'',types=this.types.map((t):Record<string,unknown>=>({...t,available:this.overrides.get(context+':'+t.id)??t.available}));return structuredClone(view==='host'?this.host:view==='types'?types:view==='type'?types.find(t=>t.id===url.searchParams.get('id')):null);},
 write(body:Record<string,unknown>){this.commands.push(structuredClone(body));const type=this.types.find(t=>t.id===body.id);if(!type)throw new Error('Unknown type');if(body.changes){Object.assign(type,body.changes);return structuredClone(type);}if(body.mode==='tenant')type.available=body.available;else this.overrides.set(String(body.context)+':'+type.id,Boolean(body.available));return structuredClone({...type,available:body.available});},
};}
