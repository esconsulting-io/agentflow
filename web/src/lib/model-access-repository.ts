import type { LLMConfigurationSaveOptions, LLMKeyTestOptions, LLMModelDiscoveryOptions, LLMModelAvailabilityOptions } from "./responses/resources/models.ts";
import type { LLMProviderConfiguration, LLMKeyTestResult } from "./responses/models.ts";
import type {ModelAccessConfiguration,ModelAccessCatalog,ModelAccessHost} from './model-access';
export interface ModelAccessRepository {
 readVision?(signal:AbortSignal):Promise<import('./pdf-vision').PdfVision>;
 saveVision?(model:string,signal:AbortSignal):Promise<void>;
 readonly mode:'demo'|'live';
 readonly embeddingPolicy?:'provider-allowlist'|'tenant-selection';
 subscribeHost?(listener:(host:ModelAccessHost)=>void):()=>void;
 cachedHost?():ModelAccessHost|null;
 cachedSnapshot?():{config:ModelAccessConfiguration;catalog:ModelAccessCatalog}|null;
 hostAndSnapshot?(signal:AbortSignal):Promise<{host:ModelAccessHost;config?:ModelAccessConfiguration;catalog?:ModelAccessCatalog;readError?:unknown}>;
 warmUp?():void;
 retire?():void;
 host(signal:AbortSignal):Promise<ModelAccessHost>;
 readConfigurations(signal:AbortSignal):Promise<ModelAccessConfiguration>;
 readModelOptions(signal:AbortSignal,options?:{refresh?:boolean}):Promise<ModelAccessCatalog>;
 saveProvider?(options:LLMConfigurationSaveOptions,signal:AbortSignal):Promise<LLMProviderConfiguration>;
 removeProvider?(uuid:string,signal:AbortSignal):Promise<boolean>;
 setSource?(mode:'platform'|'byo',signal:AbortSignal):Promise<ModelAccessConfiguration>;
 setAvailability?(options:LLMModelAvailabilityOptions,signal:AbortSignal):Promise<ModelAccessConfiguration>;
 setEmbedding?(options:{enabled_embedding_models:string[]},signal:AbortSignal):Promise<ModelAccessConfiguration>;
 testCredentials?(options:LLMKeyTestOptions,signal:AbortSignal):Promise<LLMKeyTestResult>;
 discoverModels?(options:LLMModelDiscoveryOptions,signal:AbortSignal):Promise<ModelAccessCatalog>;
}
import {parseModelAccessHost,parseModelAccessConfiguration,parseModelAccessCatalog,parseModelAccessProvider} from './model-access.ts';
export class ModelAccessReadError extends Error{readonly reason:'denied'|'unavailable';constructor(reason:'denied'|'unavailable'){super(reason==='denied'?'Model access permission denied.':'Model access read unavailable.');this.reason=reason;}}
export class ModelAccessWriteError extends Error {
 readonly outcome:'rejected'|'unconfirmed';
 constructor(outcome:'rejected'|'unconfirmed'){super(outcome==='rejected'?'Model access change rejected.':'Model access result unconfirmed.');this.outcome=outcome;}
}
export interface ModelAccessTransport {read(view:'host'|'config'|'catalog',signal:AbortSignal,refresh?:boolean):Promise<unknown>;command(operation:'source'|'test'|'discover'|'provider-save'|'provider-remove'|'availability'|'embedding',body:unknown,signal:AbortSignal):Promise<unknown>}
export function createModelAccessRepository(transport:ModelAccessTransport):ModelAccessRepository{
 return{mode:'demo',async setEmbedding(options,signal){return parseModelAccessConfiguration(await transport.command('embedding',options,signal));},async setAvailability(options,signal){return parseModelAccessConfiguration(await transport.command('availability',options,signal));},async removeProvider(uuid,signal){const value=await transport.command('provider-remove',{uuid},signal);if(typeof value!=='boolean')throw new ModelAccessWriteError('unconfirmed');return value;},async saveProvider(options,signal){const value=await transport.command('provider-save',options,signal) as LLMProviderConfiguration;if(!value||typeof value.uuid!=='string'||!value.uuid||value.provider!==options.provider||!Array.isArray(value.allowed_models)||typeof value.has_custom_key!=='boolean')throw new ModelAccessWriteError('unconfirmed');return {...parseModelAccessProvider(value),model_preferences:null};},async host(signal){return parseModelAccessHost(await transport.read('host',signal));},async readConfigurations(signal){return parseModelAccessConfiguration(await transport.read('config',signal));},async readModelOptions(signal,options){return parseModelAccessCatalog(await transport.read('catalog',signal,options?.refresh));},async setSource(mode,signal){return parseModelAccessConfiguration(await transport.command('source',{mode},signal));},async testCredentials(options,signal){const value=await transport.command('test',options,signal) as LLMKeyTestResult;if(!value||typeof value.valid!=='boolean'||!Array.isArray(value.tested_models)||!value.tested_models.every(id=>typeof id==='string')||!(value.error===null||typeof value.error==='string'))throw new Error('Invalid model test result.');return{valid:value.valid,error:value.error,tested_models:[...value.tested_models]};},async discoverModels(options,signal){return parseModelAccessCatalog(await transport.command('discover',options,signal));}};
}
