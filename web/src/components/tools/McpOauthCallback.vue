<script setup lang="ts">
import { deliverMcpCode } from '../../lib/mcp-oauth-handoff';
import {nextTick,onBeforeUnmount,ref,watch} from 'vue';
import {AcornBox,AcornButton,AcornInlineAlert,AcornLoadingIndicator,AcornStack} from '@esconsulting-io/acorn-ui-vue';
import {AcornHeading,AcornText} from '../AcornTypography';
import type {RuntimeConfig} from '../../lib/runtime-config';
import {contextUrl,createSdkScopeDirectory,type WorkspaceContext} from '../../lib/workspace-scope';
import type {AuthenticatedWorkspace} from '../../lib/types';
import {createSdkTenantAccess} from '../../lib/sdk-tenant-access';
import {createSdkToolsRepository} from '../../lib/sdk-tools-repository';
import {defaultDemoContext,demoScopeDirectory} from '../../lib/demo-scope-directory';
import {createDemoToolsRepository} from '../../lib/demo-tools-repository';
import {toolsContextKey} from '../../lib/tools-workspace';
import {consumeOauthTransaction,MCP_CALLBACK_PATH,MCP_RETURN_PATH,oauthAllowed,oauthPrincipalIdentity,oauthStateDigest,readOauthTransaction,setOauthFlash} from '../../lib/mcp-oauth';
import type {McpOauthTransaction} from '../../lib/mcp-oauth';
const props=defineProps<{config:RuntimeConfig|null;workspace?:AuthenticatedWorkspace|null;sessionResolved:boolean;href:string}>();
const emit=defineEmits<{done:[result:{returnTo:string;context?:WorkspaceContext}]}>();
const phase=ref<'pending'|'error'>('pending'),message=ref(''),heading=ref<HTMLHeadingElement|null>(null);
let started=false,alive=true,resolvedContext:WorkspaceContext|undefined,returnTo=MCP_RETURN_PATH;

const request=new AbortController();
function flash(t:McpOauthTransaction,text:string,tone:'status'|'alert',select:boolean){setOauthFlash(sessionStorage,{contextKey:t.contextKey,identityKey:t.identityKey,serverId:t.serverId,serverName:t.serverName,message:text,tone,select,createdAt:Date.now()});}
async function fail(text:string,t?:McpOauthTransaction){if(!alive)return;phase.value='error';message.value=text;if(t)flash(t,text,'alert',false);await nextTick();heading.value?.focus({preventScroll:true});}
async function complete(){
 if(started)return;
 const fragment=new URL(props.href).hash;
 if(fragment){
  started=true;
  const delivered=await deliverMcpCode(sessionStorage,fragment).catch(()=>false);
  if(!delivered)await fail('This OAuth link has expired or was already used. Start the connection again from MCPs.');
  return;
 }
 if(!props.sessionResolved)return;started=true;
 const t=readOauthTransaction(sessionStorage);if(!props.config||props.config.mode!=='preview'&&!props.workspace){consumeOauthTransaction(sessionStorage);await fail('Sign in and start the connection again. The authenticated MCP session is unavailable.');return;}
 if(!t){consumeOauthTransaction(sessionStorage);await fail('This OAuth link has expired or was already used. Start the connection again from MCPs.');return;}
 returnTo=t.returnTo;
 if(props.config.mode==='preview'&&t.target&&t.target.provider!==defaultDemoContext.provider.provider_id){consumeOauthTransaction(sessionStorage);await fail('The workspace changed. Start the connection again in the intended workspace.',t);return;}
 try{
  let repository;
  if(props.config.mode==='preview'){
   resolvedContext=await demoScopeDirectory.resolve(defaultDemoContext.provider,t.target,request.signal);repository=createDemoToolsRepository();
  }else{
   let client=props.workspace!.agentflow;const url=new URL(t.returnTo,window.location.origin);
   if(props.workspace!.tenantMode==='standalone'||props.config.agentflow.tenantSwitching){
    const access=createSdkTenantAccess({client});await access.list(request.signal);const selected=access.select(url.searchParams.get('tenant')??'');client=selected.client;
   }
   const directory=createSdkScopeDirectory(client),provider=(await directory.providers(request.signal)).find(item=>item.provider_id===url.searchParams.get('provider'));
   if(!provider)throw new Error('Unavailable workspace.');
   resolvedContext=await directory.resolve(provider,t.target,request.signal);repository=createSdkToolsRepository({client,context:resolvedContext});
  }
  const host=await repository.host(resolvedContext,request.signal),context={key:toolsContextKey(resolvedContext),host};
  if(!alive||request.signal.aborted)return;
  if(!oauthAllowed(context)||context.key!==t.contextKey||oauthPrincipalIdentity(context)!==t.identityKey||contextUrl(new URL(t.returnTo,window.location.origin),resolvedContext)!==t.returnTo){consumeOauthTransaction(sessionStorage);await fail('The workspace changed. Start the connection again in the intended workspace.',t);return;}
  const params=new URL(props.href).searchParams,code=params.get('code'),state=params.get('state'),providerError=params.get('error');
  if(consumeOauthTransaction(sessionStorage)?.id!==t.id){await fail('This OAuth link has expired or was already used. Start the connection again from MCPs.',t);return;}
  if(!state||await oauthStateDigest(state)!==t.stateDigest){await fail('This OAuth response is missing or invalid. Start the connection again.',t);return;}
  if(providerError){await fail(providerError==='access_denied'?'Authorization was declined. The connection was not changed.':'Authorization failed. Start the connection again.',t);return;}
  if(!code){await fail('This OAuth response is missing its authorization code. Start the connection again.',t);return;}
  const credential=await repository.exchangeMcpOauth(context,t.serverId,{code,state,redirect_uri:new URL(MCP_CALLBACK_PATH,new URL(props.href).origin).toString()},request.signal);
  if(!alive||request.signal.aborted)return;
  const notice=credential.needs_reauth?t.serverName+' connected, but it still needs re-authorization.':credential.status==='active'?t.serverName+' connected.':t.serverName+' authorization returned an inactive credential.';
  flash(t,notice,credential.needs_reauth||credential.status!=='active'?'alert':'status',true);emit('done',{returnTo:t.returnTo,context:resolvedContext});
 }catch{if(alive&&!request.signal.aborted)await fail('Completing the connection failed. Start again from MCPs.',t);}
}
watch(()=>props.sessionResolved,complete,{immediate:true});
onBeforeUnmount(()=>{alive=false;request.abort();});
function back(){emit('done',{returnTo,...(props.config?.mode==='preview'&&resolvedContext?{context:resolvedContext}:{})});}
</script>
<template>
 <main class="mcp-oauth-callback" aria-labelledby="mcp-callback-title"><AcornBox><AcornStack>
  <AcornHeading size="sm"><h1 id="mcp-callback-title" ref="heading" tabindex="-1">{{phase==='pending'?'Completing MCP connection':'MCP connection'}}</h1></AcornHeading>
  <template v-if="phase==='pending'"><AcornLoadingIndicator aria-hidden="true"/><AcornText role="status"><p>Completing MCP connection…</p></AcornText></template>
  <template v-else><AcornInlineAlert tone="critical" announcement="assertive"><div data-acorn-inline-alert-message>{{message}}</div></AcornInlineAlert><AcornButton variant="primary"><button type="button" @click="back">Back to MCPs</button></AcornButton></template>
 </AcornStack></AcornBox></main>
</template>
<style scoped>
.mcp-oauth-callback{display:grid;block-size:100%;inline-size:100%;overflow:auto;place-items:center;}
.mcp-oauth-callback>acorn-box{box-sizing:border-box;inline-size:100%;max-inline-size:480px;}
</style>
