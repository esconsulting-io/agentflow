import {computed,ref,watch} from 'vue';
import {flattenModelCatalog,tenantEmbeddingCovered} from './model-access.ts';
import type {ModelAccessCatalog,ModelAccessConfiguration,ModelEmbeddingPolicy} from './model-access.ts';
import {ModelAccessWriteError} from './model-access-repository.ts';
import type {ModelAccessRepository} from './model-access-repository.ts';
export type ModelSourceMode='platform'|'byo';
export function tenantSourceReadiness(config:ModelAccessConfiguration,catalog:ModelAccessCatalog,embeddingPolicy:ModelEmbeddingPolicy='provider-allowlist'):string[]{
 const external=new Set(config.provider_options.filter(p=>p.provider_type==='external').map(p=>p.provider));
 const keyed=config.configurations.filter(c=>c.has_custom_key&&c.provider_type!=='external'&&!external.has(c.provider));
 const models=flattenModelCatalog(catalog),covered=models.filter(m=>keyed.some(c=>c.provider===m.provider&&c.allowed_models.includes(m.id)));
 const messages:string[]=[];
 if(!keyed.length)messages.push('Add at least one provider key.');
 if(!covered.some(m=>m.category==='chat'))messages.push('Allow at least one chat model.');
 const embeddingReady=embeddingPolicy==='tenant-selection'?tenantEmbeddingCovered(config,catalog,new Set(keyed.map(key=>key.provider))):covered.some(m=>m.provider==='openai'&&m.category==='embedding');
 if(!embeddingReady)messages.push(embeddingPolicy==='tenant-selection'?'Choose an embedding model backed by a saved provider key for knowledge base search.':'Allow one OpenAI embedding model for knowledge base search.');
 return messages;
}
export function createModelAccessSource(options:{embeddingPolicy?:()=>ModelEmbeddingPolicy;config:()=>ModelAccessConfiguration|null;catalog:()=>ModelAccessCatalog|null;canManage:()=>boolean;contextKey?:()=>string;repository:()=>ModelAccessRepository;accept:(value:ModelAccessConfiguration)=>void}){
 const draft=ref<ModelSourceMode|null>(null),busy=ref(false),uncertain=ref(false),error=ref<string|null>(null),status=ref<string|null>(null);
 const persisted=computed<ModelSourceMode>(()=>options.config()?.mode==='byo'?'byo':'platform'),mode=computed(()=>draft.value??persisted.value),dirty=computed(()=>mode.value!==persisted.value);
 const readiness=computed(()=>{const c=options.config(),m=options.catalog();return c&&m?tenantSourceReadiness(c,m,options.embeddingPolicy?.()):[];});
 let request:AbortController|null=null,alive=true,intended:ModelSourceMode|null=null;
 const stopContext=watch(()=>options.contextKey?.(),()=>{request?.abort();request=null;busy.value=false;uncertain.value=false;intended=null;error.value=null;status.value=null;},{flush:'sync'});
 function select(value:ModelSourceMode){if(!options.canManage()||busy.value||uncertain.value)return;draft.value=value===persisted.value?null:value;error.value=null;status.value=null;}
 async function save(){
  const repository=options.repository();if(!alive||!options.canManage()||busy.value||uncertain.value||!dirty.value||!repository.setSource)return;
  error.value=null;status.value=null;
  if(mode.value==='byo'&&readiness.value.length){error.value=`Finish tenant key setup before saving. ${readiness.value.join(' ')}`;return;}
  const current=request=new AbortController(),wanted=intended=mode.value,context=options.contextKey?.();busy.value=true;let acknowledged=false;
  const accepts=()=>alive&&current===request&&!current.signal.aborted&&context===options.contextKey?.();
  try{await repository.setSource(wanted,current.signal);acknowledged=true;const updated=await repository.readConfigurations(current.signal);if(!accepts())return;
   if(updated.mode!==wanted)throw new ModelAccessWriteError('unconfirmed');options.accept(updated);draft.value=null;status.value=wanted==='byo'?'Tenant keys saved as the active source.':'Platform keys saved as the active source.';
  }catch(cause){if(!accepts())return;uncertain.value=acknowledged||!(cause instanceof ModelAccessWriteError&&cause.outcome==='rejected');error.value=uncertain.value?'Couldn’t confirm the source change. Check saved state before trying again.':'Couldn’t save source. Your selection is still available to retry.';
  }finally{if(current===request)busy.value=false;}
 }
 async function reconcile(){if(!alive||busy.value||!uncertain.value)return;const current=request=new AbortController(),context=options.contextKey?.();const accepts=()=>alive&&current===request&&!current.signal.aborted&&context===options.contextKey?.();busy.value=true;try{const updated=await options.repository().readConfigurations(current.signal);if(!accepts())return;options.accept(updated);uncertain.value=false;error.value=null;if(updated.mode===intended){draft.value=null;status.value='Saved source confirmed.';}}catch{if(accepts())error.value='Couldn’t check saved state. Try checking again.';}finally{if(current===request)busy.value=false;}}
 function reset(){request?.abort();request=null;busy.value=false;uncertain.value=false;intended=null;draft.value=null;error.value=null;status.value=null;}
 function dispose(){alive=false;stopContext();request?.abort();request=null;draft.value=null;}
 return{mode,persisted,dirty,readiness,busy,uncertain,error,status,select,save,reconcile,reset,dispose};
}
