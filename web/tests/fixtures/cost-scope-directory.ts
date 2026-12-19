import {demoScopeDirectory as original,defaultDemoContext} from '../../src/lib/demo-scope-directory.ts';
import {contextUrl,type ScopeDirectory} from '../../src/lib/workspace-scope.ts';
export {defaultDemoContext};
export const demoScopeDirectory:ScopeDirectory={...original,async resolve(provider,target,signal){
 const context=await original.resolve(provider,target,signal);
 if(location.pathname!=='/configuration/cost')return context;
 const url=new URL(contextUrl(new URL('/demo/cost/authorizeContext',location.origin),context),location.origin);
 url.searchParams.set('path',JSON.stringify(context.path?.path??[]));
 const response=await fetch(url,{signal,cache:'no-store'});if(!response.ok||(await response.json()).allowed!==true)throw new Error('Synthetic context authorization denied.');
 signal.throwIfAborted();return context;
}};
