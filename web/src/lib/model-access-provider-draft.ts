import {computed,shallowRef} from 'vue';
import {flattenModelCatalog,providerOptions} from './model-access.ts';
import type {ModelAccessCatalog,ModelAccessConfiguration,ModelEmbeddingPolicy} from './model-access.ts';

export interface ModelProviderDraft {
 provider:string;
 name:string;
 saved:ModelAccessConfiguration['configurations'][number]|null;
 allowed:string[];
 authMode:'api_key'|'aws_credentials';
 region:string;
 apiKey:string;
 accessKeyId:string;
 secretAccessKey:string;
 sessionToken:string;
 query:string;
 revision:number;
}
export type ProviderDraftField='apiKey'|'accessKeyId'|'secretAccessKey'|'sessionToken'|'region'|'authMode'|'query';
export function createModelProviderDraft(options:{embeddingPolicy?:()=>ModelEmbeddingPolicy;config:()=>ModelAccessConfiguration|null;catalog:()=>ModelAccessCatalog|null;canEdit:()=>boolean;canOpen?:()=>boolean}){
 const value=shallowRef<ModelProviderDraft|null>(null),allowedBaseline=shallowRef<string[]>([]);
 const models=computed(()=>options.catalog()&&value.value?flattenModelCatalog(options.catalog()!).filter(m=>m.provider===value.value!.provider&&(options.embeddingPolicy?.()!=='tenant-selection'||m.category!=='embedding')).sort((a,b)=>a.category.localeCompare(b.category)||a.name.localeCompare(b.name)):[]);
 const dirty=computed(()=>{const d=value.value;if(!d)return false;const baseline=allowedBaseline.value;return Boolean(d.apiKey||d.accessKeyId||d.secretAccessKey||d.sessionToken||d.region!==(d.saved?.aws_region??'')||d.authMode!==(d.saved?.auth_mode==='aws_credentials'?'aws_credentials':'api_key')||JSON.stringify([...d.allowed].sort())!==JSON.stringify([...baseline].sort()));});
 function clear(){const d=value.value;if(d){d.apiKey='';d.accessKeyId='';d.secretAccessKey='';d.sessionToken='';d.allowed=[];}allowedBaseline.value=[];value.value=null;}
 function open(provider:string){if(!(options.canOpen?.()??options.canEdit()))return;const config=options.config();if(!config)return;clear();const descriptor=providerOptions(config).find(p=>p.provider===provider);if(!descriptor)return;const saved=config.configurations.find(c=>c.provider===provider)??null;const known=options.catalog()?flattenModelCatalog(options.catalog()!).filter(m=>m.provider===provider&&(options.embeddingPolicy?.()!=='tenant-selection'||m.category!=='embedding')):[],allowed=(saved?.allowed_models??[]).filter(id=>known.some(m=>m.id===id));allowedBaseline.value=[...allowed];value.value={provider,name:descriptor.display_name,saved:saved?structuredClone(saved):null,allowed,authMode:saved?.auth_mode==='aws_credentials'?'aws_credentials':'api_key',region:saved?.aws_region??'',apiKey:'',accessKeyId:'',secretAccessKey:'',sessionToken:'',query:'',revision:0};}
 function edit(field:ProviderDraftField,text:string){const d=value.value;if(!d||!(field==='query'?(options.canOpen?.()??options.canEdit()):options.canEdit()))return;if(field==='authMode'&&text!=='api_key'&&text!=='aws_credentials')return;value.value={...d,[field]:text,revision:d.revision+(field==='query'?0:1)};}
 function toggle(id:string,enabled:boolean){const d=value.value;if(!d||!options.canEdit()||!(models.value.some(m=>m.id===id)||!enabled&&d.allowed.includes(id)))return;value.value={...d,allowed:enabled?[...new Set([...d.allowed,id])]:d.allowed.filter(x=>x!==id),revision:d.revision+1};}
 function reconcileModels(){const d=value.value;if(!d)return;const allowed=d.allowed.filter(id=>models.value.some(m=>m.id===id));allowedBaseline.value=allowedBaseline.value.filter(id=>models.value.some(m=>m.id===id));value.value={...d,allowed,revision:d.revision+1};}
 function refreshSaved(preserve:boolean){const d=value.value;if(!d)return;
  if(!preserve){
   open(d.provider);
   if(d.query)edit('query',d.query);
   return;
  }
  const saved=options.config()?.configurations.find(c=>c.provider===d.provider)??null,sameSelection=saved?.uuid===d.saved?.uuid&&JSON.stringify([...(saved?.allowed_models??[])].sort())===JSON.stringify([...(d.saved?.allowed_models??[])].sort());if(!sameSelection)allowedBaseline.value=(saved?.allowed_models??[]).filter(id=>models.value.some(m=>m.id===id));value.value={...d,saved:saved?structuredClone(saved):null,revision:d.revision+1};}
 return{value,models,dirty,open,clear,edit,toggle,reconcileModels,refreshSaved};
}
