import {demoScopeDirectory as original,defaultDemoContext} from './cost-scope-directory.ts';
import {validateContext,type ScopeDirectory} from '../../src/lib/workspace-scope.ts';
export {defaultDemoContext};
let toolsVariant=/^\/(configuration\/tools|chat)(?:\/|$)/.test(location.pathname)&&['hq','account'].includes(new URLSearchParams(location.search).get('scopeType')??'');
const enabled=()=>toolsVariant&&/^\/(configuration\/tools|chat)(?:\/|$)/.test(location.pathname);
async function read(operation:string,params:Record<string,string>,signal:AbortSignal){const response=await fetch('/demo/tools/scope-directory.json?'+new URLSearchParams({operation,...params}),{signal,cache:'no-store'});if(!response.ok)throw new Error('Directory unavailable.');signal.throwIfAborted();return response.json();}
export const demoScopeDirectory:ScopeDirectory={
 async providers(signal){return enabled()?read('providers',{},signal):original.providers(signal);},
 async options(provider,index,parents,signal){return enabled()?read('options',{index:String(index),parents:JSON.stringify(parents)},signal):original.options(provider,index,parents,signal);},
 async resolve(provider,target,signal){if(!enabled())return original.resolve(provider,target,signal);const context=await read('resolve',{target:JSON.stringify(target)},signal);if(context.path)validateContext(context.provider,context.path);return context;},
};
