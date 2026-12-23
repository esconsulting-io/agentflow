import {computed,ref,watch} from 'vue';
import {defaultEmbeddingModel,providerOptions} from './model-access.ts';
import type {ModelAccessCatalog,ModelAccessConfiguration} from './model-access.ts';
import {ModelAccessWriteError} from './model-access-repository.ts';
import type {ModelAccessRepository} from './model-access-repository.ts';
export interface ModelEmbeddingChoice{id:string;label:string;provider:string;group:string}
export interface ModelEmbeddingView{selected:string;label:string;choices:ModelEmbeddingChoice[];dirty:boolean;busy:boolean;uncertain:boolean;canEdit:boolean;canSave:boolean;invalid:boolean;error:string|null;status:string|null;available:boolean}
export function embeddingModels(config:ModelAccessConfiguration|null,catalog:ModelAccessCatalog|null){
 if(!config||!catalog)return [];
 const models=config.mode==='platform'?catalog.agentflow_catalog_models:catalog.byo_credential_models;
 return models.filter(model=>model.category==='embedding');
}
export function savedEmbedding(config:ModelAccessConfiguration|null){return config?.enabled_embedding_models.find(id=>id.trim())??defaultEmbeddingModel;}
export function createModelAccessEmbedding(options:{config:()=>ModelAccessConfiguration|null;catalog:()=>ModelAccessCatalog|null;repository:()=>ModelAccessRepository;contextKey:()=>string;canManage:()=>boolean;available:()=>boolean;blocked:()=>boolean;accept:(snapshot:ModelAccessConfiguration)=>void}){
 const draft=ref<string|null>(null),busy=ref(false),uncertain=ref(false),error=ref<string|null>(null),status=ref<string|null>(null);
 let alive=true,request:AbortController|null=null,target:string|null=null;
 const models=computed(()=>embeddingModels(options.config(),options.catalog())),saved=computed(()=>savedEmbedding(options.config())),selected=computed(()=>draft.value??saved.value),dirty=computed(()=>selected.value!==saved.value);
 const choices=computed<ModelEmbeddingChoice[]>(()=>{const config=options.config();return models.value.filter(m=>m.available!==false).map(m=>({id:m.id,label:m.name||m.id,provider:m.provider,group:config?providerOptions(config).find(p=>p.provider===m.provider)?.display_name??m.provider:m.provider})).sort((a,b)=>a.group.localeCompare(b.group)||a.label.localeCompare(b.label));});
 const invalid=computed(()=>!choices.value.some(m=>m.id===selected.value)),available=computed(()=>options.available()&&Boolean(options.repository().setEmbedding)),canEdit=computed(()=>alive&&options.canManage()&&available.value&&!options.blocked()&&!busy.value&&!uncertain.value);
 const view=computed<ModelEmbeddingView>(()=>({selected:selected.value,label:models.value.find(m=>m.id===selected.value)?.name??selected.value,choices:choices.value,dirty:dirty.value,busy:busy.value,uncertain:uncertain.value,canEdit:canEdit.value,canSave:canEdit.value&&dirty.value&&!invalid.value,invalid:invalid.value,error:error.value,status:status.value,available:available.value}));
 const identity=()=>JSON.stringify([options.contextKey(),options.canManage(),options.available()]);
 function clear(){request?.abort();request=null;target=null;draft.value=null;busy.value=false;uncertain.value=false;error.value=null;status.value=null;}
 const stop=watch(identity,clear,{flush:'sync'});
 function choose(id:string){if(!canEdit.value||!choices.value.some(m=>m.id===id))return;draft.value=id===saved.value?null:id;error.value=null;status.value=null;}
 async function save(){if(!view.value.canSave)return;const captured=identity(),wanted=selected.value,current=request=new AbortController();target=wanted;busy.value=true;status.value=null;let acknowledged=false;const accepts=()=>alive&&request===current&&!current.signal.aborted&&captured===identity();
  try{await options.repository().setEmbedding!({enabled_embedding_models:[wanted]},current.signal);acknowledged=true;if(!accepts())return;const snapshot=await options.repository().readConfigurations(current.signal);if(!accepts())return;if(snapshot.enabled_embedding_models.length!==1||snapshot.enabled_embedding_models[0]!==wanted)throw new ModelAccessWriteError('unconfirmed');options.accept(snapshot);draft.value=null;target=null;error.value=null;status.value='Embedding model saved.';}
  catch(cause){if(!accepts())return;uncertain.value=acknowledged||!(cause instanceof ModelAccessWriteError&&cause.outcome==='rejected');error.value=uncertain.value?'Couldn’t confirm embedding model. Check saved state before trying again.':'Couldn’t save embedding model. Your selection is still available. Use Save settings to try again.';}
  finally{if(request===current){request=null;busy.value=false;}}
 }
 async function reconcile(){if(!alive||busy.value||!uncertain.value)return;const captured=identity(),current=request=new AbortController();busy.value=true;try{const snapshot=await options.repository().readConfigurations(current.signal);if(!alive||request!==current||current.signal.aborted||captured!==identity())return;options.accept(snapshot);uncertain.value=false;if(snapshot.enabled_embedding_models.length===1&&snapshot.enabled_embedding_models[0]===target){draft.value=null;error.value=null;status.value='Embedding model saved.';}else{error.value='Saved embedding differs from your selection. Review and save again.';status.value=null;}target=null;}catch{if(request===current)error.value='Couldn’t check saved embedding. Try checking again.';}finally{if(request===current){request=null;busy.value=false;}}}
 function dispose(){alive=false;clear();stop();}
 return{view,dirty,busy,uncertain,choose,save,reconcile,clear,dispose};
}
