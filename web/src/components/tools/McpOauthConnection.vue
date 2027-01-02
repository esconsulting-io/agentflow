<script setup lang="ts">
import {computed,onBeforeUnmount,onMounted,ref,shallowRef,toRaw,watch} from 'vue';
import {AcornButton,AcornContentSection,AcornDisclosure,AcornInformationList,AcornLoadingIndicator,AcornStack} from '@es-agentflow/acorn-ui-vue';
import {AcornHeading,AcornText} from '../AcornTypography';
import type { McpCredential as McpCredentialResponse, McpServer } from "../../lib/responses/mcp.ts";
import type { ScopeRefResponse as ScopeRef } from '@es-agentflow/sdk';
import type {ToolsOperationContext,ToolsRepository} from '../../lib/tools-repository';
import { listenForMcpCode } from '../../lib/mcp-oauth-handoff';
import {MCP_CALLBACK_PATH,oauthAllowed,oauthIdentity} from '../../lib/mcp-oauth';

const props=defineProps<{server:McpServer;context:ToolsOperationContext;repository:ToolsRepository;target:ScopeRef|null;returnTo:string;blocked:boolean;reauth?:boolean}>();
const emit=defineEmits<{busy:[value:boolean];self:[value:import('../../composables/useMcpDiscovery').McpSelfStatus]}>();
const state=ref<'checking'|'ready'|'error'|'starting'>('checking'),credential=shallowRef<McpCredentialResponse|null>(null),error=ref('');
const formattedExpiry=computed(()=>{const raw=credential.value?.token_expires_at;if(!raw)return '';const date=new Date(raw);return Number.isNaN(date.getTime())?raw:new Intl.DateTimeFormat(undefined,{dateStyle:'medium',timeStyle:'short'}).format(date);});
const connected=computed(()=>credential.value?.status==='active'&&!credential.value.needs_reauth&&!props.reauth);
const reconnect=computed(()=>Boolean(credential.value?.needs_reauth||props.reauth));
const authorized=computed(()=>oauthAllowed(props.context)&&props.server.allowed_credential_scopes.includes('user'));
let request:AbortController|null=null,generation=0,alive=true,pendingPopup:Window|null=null;
const key=computed(()=>JSON.stringify([props.context.key,oauthIdentity(props.context),props.server.id,authorized.value]));
async function load(){request?.abort();pendingPopup?.close();pendingPopup=null;emit('busy',false);const current=request=new AbortController(),version=++generation;state.value='checking';credential.value=null;error.value='';if(!authorized.value){state.value='error';error.value='Select and authorize a tenant workspace to connect your account.';return;}
 try{const saved=await props.repository.readSelfMcpCredential(props.context,props.server.id,current.signal);if(alive&&version===generation&&!current.signal.aborted){credential.value=saved;state.value='ready';}}
 catch{if(alive&&version===generation&&!current.signal.aborted){state.value='error';error.value='Your account status could not be checked. Retry the status read before connecting.';}}
}
watch(key,load,{immediate:true});
watch([state,credential],()=>emit('self',{contextKey:props.context.key,identityKey:oauthIdentity(props.context),serverId:props.server.id,phase:state.value==='checking'?'checking':state.value==='error'?'error':'ready',credential:credential.value}),{immediate:true});
async function connect(){
 if(!authorized.value||props.blocked||state.value!=='ready')return;
 const context=structuredClone({key:props.context.key,host:toRaw(props.context.host)});
 const serverId=props.server.id,capturedKey=key.value,version=generation,current=request=new AbortController();
 const popup=window.open('about:blank','_blank');
 if(!popup){error.value='Allow the sign-in window, then try again.';return;}
 pendingPopup=popup;popup.opener=null;state.value='starting';error.value='';emit('busy',true);
 let handoff:Awaited<ReturnType<typeof listenForMcpCode>>|undefined;
 const active=()=>alive&&version===generation&&capturedKey===key.value&&!current.signal.aborted&&oauthAllowed(props.context);
 try{
  const start=await props.repository.startMcpOauth(context,serverId,{credential_scope:'user',redirect_uri:new URL(MCP_CALLBACK_PATH,window.location.origin).href},current.signal);
  if(!active()){popup.close();return;}
  const deadline=Math.min(Date.parse(start.expires_at),Date.now()+600000);
  if(props.repository.mode==='live')handoff=await listenForMcpCode(popup,serverId,start.flow_id,deadline);
  if(!active())return;
  popup.location.href=start.authorization_url;
  while(active()&&Date.now()<deadline){
   const code=handoff?.take();
   let completionError:unknown;
   if(code){
    try{
     const complete=props.repository.completeMcpOauth;
     if(!complete)throw Error('Completing this connection is unavailable.');
     await complete(context,serverId,start.flow_id,code,current.signal);
    }catch(reason){completionError=reason;}
   }
   if(!active())return;
   const flow=await props.repository.mcpOauthStatus(context,serverId,start.flow_id,current.signal);
   if(completionError&&flow.status!=='completed')throw completionError;
   if(!active())return;
   if(flow.status==='failed')throw new Error('The provider did not complete sign-in. Check your account and reconnect.');
   if(flow.status==='completed'){
    const saved=await props.repository.readSelfMcpCredential(context,serverId,current.signal);
    if(!active())return;
    if(!saved||saved.status!=='active'||saved.needs_reauth)throw new Error('Sign-in completed, but the saved credential could not be verified. Retry account status.');
    credential.value=saved;state.value='ready';popup.close();return;
   }
   if(popup.closed)throw new Error('The sign-in window was closed. Check account status before reconnecting.');
   await new Promise<void>((resolve,reject)=>{
    const cancel=()=>{clearTimeout(timer);reject(current.signal.reason);};
    const timer=setTimeout(()=>{current.signal.removeEventListener('abort',cancel);resolve();},1500);
    current.signal.addEventListener('abort',cancel,{once:true});
   });
  }
  if(active())throw new Error('Sign-in expired. Check your account status before reconnecting.');
 }catch(reason){if(active()){state.value='ready';error.value=reason instanceof Error?reason.message:'OAuth could not complete. Check account status before reconnecting.';popup.close();}}
 finally{handoff?.close();popup.close();if(pendingPopup===popup)pendingPopup=null;if(request===current){if(state.value==='starting')state.value='ready';emit('busy',false);}}
}

function closePending(){request?.abort();pendingPopup?.close();pendingPopup=null;}
onMounted(()=>window.addEventListener('pagehide',closePending));
onBeforeUnmount(()=>{alive=false;generation++;closePending();window.removeEventListener('pagehide',closePending);emit('busy',false);});
</script>
<template>
 <AcornContentSection><AcornHeading slot="heading" size="sm"><h3>User authentication</h3></AcornHeading><AcornStack>
  <AcornText size="sm"><p>Connect your own account. This connection does not grant access to other users.</p></AcornText>
  <template v-if="state==='checking'||state==='starting'"><AcornLoadingIndicator aria-hidden="true"/><AcornText size="sm" role="status"><p>{{state==='checking'?'Checking your account…':'Waiting for provider sign-in…'}}</p></AcornText></template>
  <AcornText v-else-if="connected" size="sm" role="status"><p>Connected</p></AcornText>
  <AcornText v-if="credential?.needs_reauth||reauth" size="sm"><p>This account needs re-authorization.</p></AcornText>
  <AcornInformationList v-if="credential?.token_expires_at"><dl><div><dt>Token expiry</dt><dd><time :datetime="credential.token_expires_at">{{formattedExpiry}}</time><AcornDisclosure label="Exact expiry timestamp"><AcornText size="sm"><p>{{credential.token_expires_at}}</p></AcornText></AcornDisclosure></dd></div></dl></AcornInformationList>
  <AcornText v-if="error" size="sm" role="alert"><p>{{error}}</p></AcornText>
  <AcornButton v-if="state==='error'" variant="secondary" size="sm"><button type="button" :disabled="!authorized||blocked" @click="load">Retry account status</button></AcornButton>
  <AcornButton v-else-if="!connected" variant="secondary" size="sm" :loading="state==='starting'"><button type="button" :disabled="!authorized||blocked||state!=='ready'" @click="connect">{{reconnect?'Reconnect my account':'Connect my account'}}</button></AcornButton>
 </AcornStack></AcornContentSection>
</template>
