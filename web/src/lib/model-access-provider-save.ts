import {computed,ref,watch} from 'vue';
import type { LLMConfigurationSaveOptions } from "./responses/resources/models.ts";
import type { LLMProviderConfiguration } from "./responses/models.ts";
import {flattenModelCatalog,tenantEmbeddingCovered} from './model-access.ts';
import type {ModelAccessCatalog,ModelAccessConfiguration,ModelAccessModel,ModelEmbeddingPolicy} from './model-access.ts';
import {ModelAccessWriteError} from './model-access-repository.ts';
import type {ModelAccessRepository} from './model-access-repository.ts';
import type {ModelProviderDraft} from './model-access-provider-draft.ts';

export function providerSaveValidation(draft:ModelProviderDraft|null,models:ModelAccessModel[]):{payload:LLMConfigurationSaveOptions|null;issues:string[]}{
 if(!draft)return{payload:null,issues:[]};
 const issues:string[]=[],known=new Set(models.map(m=>m.id)),allowed=[...new Set(draft.allowed)].filter(id=>known.has(id));
 if(draft.allowed.some(id=>!known.has(id)))issues.push('Review unavailable allowed models before saving.');
 if(!models.length)issues.push('Model options are required before saving.');
 if(!allowed.length)issues.push('Choose at least one model.');
 const payload:LLMConfigurationSaveOptions={provider:draft.provider,allowed_models:allowed};
 if(draft.provider!=='bedrock'){
  if(draft.apiKey.trim())payload.api_key=draft.apiKey.trim();
  else if(!draft.saved?.has_custom_key)issues.push('Enter an API key.');
 }else{
  const fields=draft.authMode==='api_key'?[['AWS region',draft.region],['API key',draft.apiKey]]:[['AWS region',draft.region],['Access key ID',draft.accessKeyId],['Secret access key',draft.secretAccessKey],['Session token',draft.sessionToken]];
  for(const [label,value]of fields)if(value&&value!==value!.trim())issues.push(`${label} must not start or end with whitespace.`);
  if(!draft.region)issues.push('Enter an AWS region.');
  payload.auth_mode=draft.authMode;payload.aws_region=draft.region;
  const changed=!draft.saved?.has_custom_key||draft.authMode!==(draft.saved.auth_mode??'api_key')||draft.region!==(draft.saved.aws_region??'');
  if(draft.authMode==='api_key'){
   if(draft.apiKey)payload.api_key=draft.apiKey;
   else if(changed)issues.push('Enter an API key for the replacement.');
  }else{
   const replacing=changed||Boolean(draft.accessKeyId||draft.secretAccessKey||draft.sessionToken);
   if(replacing){if(!draft.accessKeyId||!draft.secretAccessKey)issues.push('Enter both Access key ID and Secret access key for a replacement.');
    else{payload.aws_access_key_id=draft.accessKeyId;payload.aws_secret_access_key=draft.secretAccessKey;if(draft.sessionToken)payload.aws_session_token=draft.sessionToken;}}
  }
 }
 return{payload:issues.length?null:payload,issues};
}
export function providerSaveCoverage(config:ModelAccessConfiguration,catalog:ModelAccessCatalog,provider:string,allowed:readonly string[],embeddingPolicy:ModelEmbeddingPolicy='provider-allowlist'):string|null{
 if(config.mode!=='byo')return null;
 const external=new Set(config.provider_options.filter(p=>p.provider_type==='external').map(p=>p.provider));
 const keyed=config.configurations.filter(c=>c.provider!==provider&&c.has_custom_key&&c.provider_type!=='external'&&!external.has(c.provider));
 const covered=flattenModelCatalog(catalog).filter(m=>m.provider===provider?allowed.includes(m.id):keyed.some(c=>c.provider===m.provider&&c.allowed_models.includes(m.id)));
 if(!covered.some(m=>m.category==='chat'))return'Keep at least one allowed chat model.';
 const embeddingReady=embeddingPolicy==='tenant-selection'?tenantEmbeddingCovered(config,catalog,new Set([provider,...keyed.map(key=>key.provider)])):covered.some(m=>m.provider==='openai'&&m.category==='embedding');
 if(!embeddingReady)return embeddingPolicy==='tenant-selection'?'Keep a provider key for the selected embedding model.':'Keep an allowed OpenAI embedding model for knowledge base search.';
 return null;
}
export interface ModelProviderSaveView{unavailable?:boolean;busy:boolean;uncertain:boolean;canSave:boolean;issues:string[];error:string|null;status:string|null;reviewReady:boolean}
export function createModelProviderSave(options:{embeddingPolicy?:()=>ModelEmbeddingPolicy;draft:()=>ModelProviderDraft|null;dirty:()=>boolean;models:()=>ModelAccessModel[];config:()=>ModelAccessConfiguration|null;catalog:()=>ModelAccessCatalog|null;repository:()=>ModelAccessRepository;contextKey:()=>string;canManage:()=>boolean;tenantMode:()=>boolean;available:()=>boolean;blocked:()=>boolean;beforeSave:()=>void;accept:(value:ModelAccessConfiguration)=>void;hydrate:()=>void}){
 const busy=ref(false),uncertain=ref(false),error=ref<string|null>(null),status=ref<string|null>(null),reviewReady=ref(false);
 let current:AbortController|null=null,alive=true,acknowledged:LLMProviderConfiguration|null=null,intended:LLMConfigurationSaveOptions|null=null,reviewSnapshot:ModelAccessConfiguration|null=null;
 const validation=computed(()=>providerSaveValidation(options.draft(),options.models()));
 const canSave=computed(()=>alive&&options.canManage()&&options.tenantMode()&&options.available()&&!options.blocked()&&!busy.value&&!uncertain.value&&options.dirty()&&Boolean(validation.value.payload)&&Boolean(options.repository().saveProvider));
 const view=computed<ModelProviderSaveView>(()=>({busy:busy.value,uncertain:uncertain.value,canSave:canSave.value,issues:validation.value.issues,error:error.value,status:status.value,reviewReady:reviewReady.value}));
 const identity=()=>{const d=options.draft();return JSON.stringify([options.contextKey(),d?.provider,d?.saved?.uuid,d?.revision,options.canManage(),options.available()]);};
 function clear(){current?.abort();current=null;busy.value=false;uncertain.value=false;error.value=null;status.value=null;reviewReady.value=false;acknowledged=null;intended=null;reviewSnapshot=null;}
 const stop=watch(identity,clear,{flush:'sync'});
 function matches(config:ModelAccessConfiguration){if(!acknowledged||!intended)return false;const saved=config.configurations.find(c=>c.uuid===acknowledged!.uuid&&c.provider===intended!.provider);return Boolean(saved?.has_custom_key&&JSON.stringify([...saved.allowed_models].sort())===JSON.stringify([...(intended.allowed_models??[])].sort()));}
 function accept(snapshot:ModelAccessConfiguration){current=null;busy.value=false;options.accept(snapshot);options.hydrate();uncertain.value=false;reviewReady.value=false;error.value=null;status.value='Provider saved.';}
 async function save(){if(!canSave.value||!validation.value.payload)return;const config=options.config(),catalog=options.catalog();if(!config||!catalog)return;const payload=validation.value.payload,coverage=providerSaveCoverage(config,catalog,payload.provider,payload.allowed_models??[],options.embeddingPolicy?.());error.value=null;status.value=null;if(coverage){error.value=coverage;return;}
  options.beforeSave();const request=current=new AbortController(),captured=identity();intended=payload;acknowledged=null;busy.value=true;const accepts=()=>alive&&current===request&&!request.signal.aborted&&captured===identity();
  try{const returned=await options.repository().saveProvider!(payload,request.signal);if(!accepts())return;acknowledged=returned;const snapshot=await options.repository().readConfigurations(request.signal);if(!accepts())return;if(!matches(snapshot))throw new ModelAccessWriteError('unconfirmed');accept(snapshot);}
  catch(cause){if(!accepts())return;uncertain.value=Boolean(acknowledged)||!(cause instanceof ModelAccessWriteError&&cause.outcome==='rejected');error.value=uncertain.value?'Couldn’t confirm provider save. Check saved state before trying again.':'Couldn’t save provider. Your credentials and model choices are still available to retry.';}
  finally{if(current===request){current=null;busy.value=false;}}
 }
 async function reconcile(){if(!alive||busy.value||!uncertain.value)return;const request=current=new AbortController(),captured=identity();busy.value=true;const accepts=()=>alive&&current===request&&!request.signal.aborted&&captured===identity();try{const snapshot=await options.repository().readConfigurations(request.signal);if(!accepts())return;if(matches(snapshot)){accept(snapshot);return;}reviewSnapshot=snapshot;reviewReady.value=true;error.value='Saved state loaded. Credential application is still unconfirmed. Review the saved provider before replacing credentials again.';}catch{if(accepts())error.value='Couldn’t check saved provider state. Try checking again.';}finally{if(current===request){current=null;busy.value=false;}}}
 function review(){if(!reviewReady.value||!reviewSnapshot||busy.value)return;const snapshot=reviewSnapshot;clear();options.accept(snapshot);options.hydrate();status.value='Saved provider loaded for review. The previous replacement remains unconfirmed.';}
 function dispose(){alive=false;clear();stop();}
 return{busy,uncertain,view,save,reconcile,review,clear,dispose};
}
