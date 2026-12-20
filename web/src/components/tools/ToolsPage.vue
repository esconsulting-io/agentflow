<script setup lang="ts">
import LoadingStatus from "../LoadingStatus.vue";
import { holdStartupWhile } from "../../composables/startup-readiness";
import {useReadRecovery} from "../../composables/useReadRecovery";
import { computed, nextTick, onBeforeUnmount,onMounted, ref, shallowReactive, shallowRef, watch } from "vue";
import { AcornBox, AcornButton, AcornConfirmationDialog, AcornPageContent, AcornStack } from "@esconsulting-io/acorn-ui-vue";
import { AcornHeading, AcornText } from '../AcornTypography';
import type { AcornPageContentRef, TabsChangeRequestDetail, TabsElement } from "@esconsulting-io/acorn-ui-vue";
import ToolsCatalogTable from "./ToolsCatalogTable.vue";
import { toolsSection, toolsSectionPath, toolsSections } from "../../lib/tools-catalog";
import type { CatalogRow, ToolsCatalogRepository, ToolsSection } from "../../lib/tools-catalog";
import type { WorkspaceContext } from '../../lib/workspace-scope';
import { contextLabel } from '../../lib/workspace-scope';
import { toolsContextKey } from '../../lib/tools-workspace';
import type { ToolsHost } from '../../lib/tools-workspace';
import "./tools.css";
import {toolsActiveElement} from '../../lib/tools-focus';
import type {PrepareToolsCloseFocus} from '../../lib/tools-focus';
import {useMcpSettings} from '../../composables/useMcpSettings';
import {useMcpDiscovery} from '../../composables/useMcpDiscovery';
import {useIntegrationSettings} from '../../composables/useIntegrationSettings';
import type {IntegrationField} from '../../lib/integration-settings';
import {contextUrl,retainScope} from '../../lib/workspace-scope';
import {MCP_RETURN_PATH,oauthPrincipalIdentity,takeOauthFlash} from '../../lib/mcp-oauth';
import ToolsScopeAvailability from './ToolsScopeAvailability.vue';
import {useToolsScopeAvailability} from '../../composables/useToolsScopeAvailability';

const props = defineProps<{ search: string; repository: ToolsCatalogRepository; selectedToolId: string | null; context?: WorkspaceContext; moduleNotice?: string; moduleNoticeError?: boolean; prepareCloseFocus: PrepareToolsCloseFocus; leaveToolTask?:()=>Promise<boolean> }>();
const emit = defineEmits<{ navigate: [path: string]; "select-tool": [tool: CatalogRow, source: HTMLButtonElement, fallback: HTMLInputElement | null]; 'host-change': [host: ToolsHost | null]; 'tool-changed': [tool: CatalogRow]; 'open-module': [source: HTMLButtonElement]; 'retry-module-refresh': []; 'focus-integration-field':[field:IntegrationField]; 'create-chat':[source:HTMLButtonElement] }>();
const activeSection = computed(() => toolsSection(props.search));
const contextKey = computed(() => toolsContextKey(props.context));
const host = shallowRef<ToolsHost | null>(null);
const hostError = shallowRef(false);
type CatalogTable = InstanceType<typeof ToolsCatalogTable>;
const tables = shallowReactive(new Map<ToolsSection, CatalogTable>());
function setCatalogTable(section: ToolsSection, table: CatalogTable | null) {
  if (table) tables.set(section, table);
  else tables.delete(section);
}
const page = ref<AcornPageContentRef | null>(null);
const pageContent = { title: 'Tools', headingId: 'agents-page-heading' };
const titleActions = shallowRef<HTMLElement | null>(null);
function headingElement() {
  return page.value?.element?.querySelector<HTMLHeadingElement>('#agents-page-heading') ?? null;
}
const accessRefreshing=ref(false),accessError=ref('');
const scope=useToolsScopeAvailability({host:()=>host.value,context:()=>props.context,repository:()=>props.repository,denied:()=>loadHost(true)});
const mcpCatalogSelection=shallowRef<{identity:number;source:HTMLButtonElement;fallback:HTMLInputElement|null}|null>(null),mcpCatalogPending=ref(false);let catalogEpoch=0;
const pending=computed(()=>Boolean(mcpCatalogPending.value||scope.busy.value||mcp.view.value?.busy||integration.view.value?.busy||[...tables.values()].some(table=>table.pending)));
const requiresLeaveGuard=computed(()=>pending.value||mcp.dirty.value||integration.dirty.value);
const mcpNotice=ref(''),mcpNoticeError=ref(false);
const mcpOauth=computed(()=>host.value?{context:{key:contextKey.value,host:host.value},repository:props.repository,target:props.context?.path?.scope??null,returnTo:props.context?contextUrl(new URL(retainScope(MCP_RETURN_PATH,props.search),window.location.origin),props.context):MCP_RETURN_PATH}:null);watch(contextKey,()=>{mcpNotice.value='';mcpNoticeError.value=false;});
const mcp=useMcpSettings({prepareCloseFocus:props.prepareCloseFocus,host:()=>host.value,key:()=>contextKey.value,repository:()=>props.repository,refresh:async()=>{const table=tables.get('mcp-servers');if(!table)throw new Error('MCP list unavailable.');return table.refresh();},created:server=>{mcpNoticeError.value=false;mcpNotice.value=server.display_name+' added.'+(server.auth_type==='oauth'?' Users can now connect their accounts.':'');}});
const discovery=useMcpDiscovery({editor:()=>mcp.view.value,context:()=>mcpOauth.value?.context??null,repository:()=>props.repository,refresh:async()=>{const table=tables.get('mcp-servers');if(!table)throw new Error('MCP list unavailable.');return table.refresh();},invalidateTools,notify:(message,error)=>{mcpNotice.value=message;mcpNoticeError.value=error;},busy:mcp.externalBusy,lock:mcp.externalLock,clearSecrets:mcp.clearSecrets,removed:mcp.removed,adopt:mcp.adopt});
const integrationNotice=ref('');watch([contextKey,()=>JSON.stringify(host.value?.identity)],()=>{integrationNotice.value='';mcpNotice.value='';mcpNoticeError.value=false;});
const integration=useIntegrationSettings({prepareCloseFocus:props.prepareCloseFocus,context:()=>host.value?{key:contextKey.value,host:host.value}:null,repository:()=>props.repository,refresh:async()=>{const table=tables.get('integrations');if(!table)throw new Error('Integration catalog unavailable.');return table.refresh();},focus:field=>emit('focus-integration-field',field),saved:record=>integrationNotice.value=record.display_name+' saved.'});
function focusLeaveAction(event: FocusEvent) {
 const dialog=event.currentTarget;
 if(!(dialog instanceof HTMLElement))return;
 requestAnimationFrame(() => {
  if(dialog.closest('acorn-confirmation-dialog[open]')&&toolsActiveElement()===dialog){
   dialog.querySelector<HTMLButtonElement>('[data-acorn-confirmation-dialog-cancel]')?.focus({preventScroll:true});
  }
 });
}
async function leaveCurrent(origin?:HTMLElement){if(pending.value)return false;if(props.leaveToolTask&&!await props.leaveToolTask())return false;if(integration.view.value)return integration.close(origin);if(mcpCatalogSelection.value)return closeMcpCatalog(origin);return mcp.close(origin);}
async function openIntegration(row:CatalogRow|null,source:HTMLElement,fallback:HTMLInputElement|null){const captured=JSON.stringify([contextKey.value,host.value?.identity]);if(!await leaveCurrent(source)||captured!==JSON.stringify([contextKey.value,host.value?.identity])||!source.isConnected)return;integrationNotice.value='';integration.open(row,source,fallback);}
async function openMcp(row:CatalogRow|null,source:HTMLButtonElement,fallback:HTMLInputElement|null){const captured=JSON.stringify([contextKey.value,host.value?.identity]);if(row&&discovery.hiddenIds.value.includes(row.id))return;if(!await leaveCurrent(source)||captured!==JSON.stringify([contextKey.value,host.value?.identity])||!source.isConnected)return;mcpNotice.value='';mcpNoticeError.value=false;mcp.open(row?.mcpInfo??null,source,fallback);}
async function browseMcpCatalog(source:HTMLButtonElement,fallback:HTMLInputElement|null){const captured=JSON.stringify([contextKey.value,host.value?.identity]);if(!catalogAvailable()||!await leaveCurrent(source)||captured!==JSON.stringify([contextKey.value,host.value?.identity])||!source.isConnected||!catalogAvailable())return;mcpCatalogSelection.value={identity:++catalogEpoch,source,fallback};}
function catalogAvailable(){return activeSection.value==='mcp-servers'&&host.value?.state==='ready'&&host.value.configurationScope!=='override'&&host.value.mcpCatalog?.list!==false&&typeof props.repository.listMcpCatalog==='function';}
const mcpCatalogView=computed(()=>{const selection=mcpCatalogSelection.value,table=tables.get('mcp-servers');return selection&&catalogAvailable()&&table?{identity:selection.identity,repository:props.repository,context:{key:contextKey.value,host:host.value!},servers:table.mcpServers,serversReady:table.mcpServersReady,refreshServers:table.refreshMcpServers,invalidateTools}:null;});
async function closeMcpCatalog(origin?: HTMLElement, explicit = false) {
  const selection = mcpCatalogSelection.value;
  if (!selection) return true;
  if (mcpCatalogPending.value) return false;
  const active = origin ?? toolsActiveElement();
  const recover = explicit || !active || active === document.body || Boolean(document.getElementById('mcp-catalog-panel')?.contains(active));
  const target = () => [selection.source, selection.fallback].find(element => element?.isConnected && element.getClientRects().length && !element.matches(':disabled'));
  const restoreFocus = props.prepareCloseFocus(target, () => !mcpCatalogSelection.value, recover ? null : active);
  mcpCatalogSelection.value = null;
  await nextTick();
  await restoreFocus?.();
  return true;
}
watch([contextKey,()=>JSON.stringify(host.value?.identity),()=>props.repository],()=>{mcpCatalogSelection.value=null;mcpCatalogPending.value=false;});
watch(activeSection,section=>{if(section!=='mcp-servers'){mcpCatalogSelection.value=null;mcpCatalogPending.value=false;}});
async function createChat(source:HTMLButtonElement){const captured=JSON.stringify([contextKey.value,host.value?.identity]);if(!host.value?.permissions.manage||host.value.state!=='ready'||host.value.configurationScope==='override'||host.value.authoring?.send===false)return;if(await leaveCurrent(source)&&captured===JSON.stringify([contextKey.value,host.value?.identity])&&source.isConnected)emit('create-chat',source);}
async function invalidateTools(){const table=tables.get('tools');if(!table)throw new Error('Tools catalog unavailable.');await table.refresh();}
defineExpose({headingElement,mcpCatalogView,mcpCatalogBusy:(value:boolean)=>{mcpCatalogPending.value=value;},closeMcpCatalog:(origin?:HTMLElement)=>closeMcpCatalog(origin,true),pending,requiresLeaveGuard,requestWorkspaceLeave:async(action:()=>void,origin?:HTMLElement)=>{if(await leaveCurrent(origin))action();},refreshAccess:()=>loadHost(true), refreshTools: async () => { const table = tables.get('tools');if (!table) throw new Error('Tools catalog unavailable.');return table.refresh(); },integrationView:integration.view,integrationEditable:integration.editable,integrationChange:integration.change,integrationClear:integration.clear,integrationCanRemoveCredential:integration.canRemoveCredential,integrationRemoveCredential:integration.removeCredential,integrationSave:()=>integration.save(),integrationSaveAndTest:()=>integration.save(true),integrationTest:integration.test,integrationCanTest:integration.canTest,integrationTestAvailable:integration.testAvailable,integrationRefresh:integration.refresh,integrationReviewTest:integration.reviewTest,integrationResolveTest:integration.resolveTest,closeIntegration:(origin?:HTMLElement)=>integration.close(origin,true),mcpDiscovery:discovery.view,mcpCanTest:discovery.canTest,mcpCanRemove:discovery.editable,mcpTest:discovery.test,mcpReconcile:discovery.refresh,mcpRetryTools:discovery.retrySaved,mcpSelf:discovery.self,mcpRemove:discovery.requestRemove,mcpOauth,mcpOauthBusy:mcp.oauthBusy,mcpView:mcp.view,mcpEditable:mcp.editable,mcpChange:mcp.change,mcpClear:mcp.clear,mcpHeader:mcp.changeHeader,mcpAddHeader:mcp.addHeader,mcpRemoveHeader:mcp.removeHeader,mcpCreate:mcp.create,mcpSave:mcp.save,mcpCredentials:mcp.saveCredentials,mcpRefresh:mcp.refresh,closeMcp:(origin?:HTMLElement)=>mcp.close(origin,true) });
watch(host, value => emit('host-change', value), { flush: 'sync' });
watch(host,async value=>{if(value?.state!=='ready')return;const flash=takeOauthFlash(sessionStorage);if(!flash)return;const key=contextKey.value,identity=oauthPrincipalIdentity({key,host:value});if(flash.contextKey!==key||flash.identityKey!==identity){mcpNotice.value='The workspace changed. Start the connection again in the intended workspace.';return;}mcpNotice.value=flash.message;mcpNoticeError.value=flash.tone==='alert';if(!flash.select)return;await nextTick();const table=tables.get('mcp-servers');try{const rows=await table?.refresh();await nextTick();if(contextKey.value!==key||host.value!==value)return;const row=rows?.find(row=>row.id===flash.serverId),source=document.getElementById('mcp-manage-'+flash.serverId);if(!row?.mcpInfo||!(source instanceof HTMLButtonElement)||discovery.hiddenIds.value.includes(row.id)){mcpNotice.value='The originating MCP server is no longer available. Choose a server from this collection.';mcpNoticeError.value=true;return;}mcp.open(row.mcpInfo,source,null);}catch{if(contextKey.value===key){mcpNotice.value='The returned MCP server could not be read. Retry loading this collection before continuing.';mcpNoticeError.value=true;}}});
let hostRequest: AbortController | null = null;
const hostRead = useReadRecovery<ToolsHost | null>();
let accessRetryOrigin: HTMLElement | null = null;

function pauseAccess() {
  if (!host.value) return;
  host.value = { ...host.value, permissions: {manage:false,approval:false,execute:false} };
  accessError.value = 'Workspace access could not be verified. Settings are read-only until the check succeeds.';
}

function retryAccess(retain = false) {
  if (retain) accessRetryOrigin = toolsActiveElement();
  if (hostRead.failed.value) hostRead.retry();
  else void loadHost(retain);
}
async function loadHost(retain=false, prefetchRows=false) {
  hostRequest?.abort();if(!retain){host.value = null;accessError.value='';accessRetryOrigin=null;}hostError.value = false;accessRefreshing.value=true;
  const current = hostRequest = new AbortController();
  try {
    const repository = props.repository, context = props.context, section = activeSection.value;
    let useBundled = prefetchRows;
    await hostRead.start(async signal => {
      const combined = AbortSignal.any([signal,current.signal]);
      const allowBundled = useBundled;
      useBundled = false;
      let result: ToolsHost;
      let rows: CatalogRow[] | undefined;
      let listFailed = false;
      if (allowBundled && repository.hostAndList) {
        const bundled = await repository.hostAndList(context, section, combined);
        result = bundled.host;
        rows = bundled.rows;
        listFailed = bundled.listError !== undefined;
      } else {
        result = await repository.host(context, combined);
      }
      if (current === hostRequest && !signal.aborted && !current.signal.aborted){
        const origin = accessRetryOrigin;
        accessRetryOrigin = null;
        host.value = result;hostError.value=false;accessError.value='';
        if (rows !== undefined) tables.get(section)?.adoptRecords(rows);
        else if (listFailed) tables.get(section)?.failLoad();
        await nextTick();
        if (origin && section === activeSection.value && !signal.aborted && current === hostRequest) {
          const active = toolsActiveElement();
          if (active === document.body || active === origin) tables.get(section)?.focusSearch();
        }
      }
      return result;
    }, () => { if (retain && current === hostRequest && !current.signal.aborted) pauseAccess(); });
  } catch {
    if (current === hostRequest && !current.signal.aborted){hostError.value = true;if(retain&&host.value){host.value={...host.value,permissions:{manage:false,approval:false,execute:false}};accessError.value='Workspace access could not be verified. Settings are read-only until the check succeeds.';}}
  }finally{if(current===hostRequest&&!current.signal.aborted)accessRefreshing.value=false;}
}
watch([contextKey, () => props.repository], ()=>{
  const cached = props.repository.cachedHost?.(props.context) ?? null;
  if (cached) {
    host.value = cached;hostError.value = false;accessError.value = '';
    void loadHost(true, true);
  } else {
    void loadHost(false, true);
  }
}, { immediate: true });
watch(()=>props.repository,(repository,_previous,cleanup)=>{const unsubscribe=repository.subscribeHost?.(value=>{host.value=value;});if(unsubscribe)cleanup(unsubscribe);},{immediate:true});
function refreshFocusedAccess(){if(hostRead.failed.value)hostRead.wake();else if(!hostRead.pending.value&&host.value?.state==='ready')void loadHost(true);}
onMounted(()=>window.addEventListener('focus',refreshFocusedAccess));
onBeforeUnmount(() => { window.removeEventListener('focus',refreshFocusedAccess);hostRequest?.abort();hostRequest = null; });

function changeSection(event: CustomEvent<TabsChangeRequestDetail>) {
  const section = toolsSections.find(section => section.id === event.detail.value);
  if (!section || section.id === activeSection.value) return;
  const tabs = event.target as TabsElement;
  tabs.value = activeSection.value;
  const accept=()=>{tabs.value=section.id;emit('navigate',toolsSectionPath(section.id,props.search));};
  void leaveCurrent(document.activeElement instanceof HTMLElement?document.activeElement:undefined).then(accepted=>{if(accepted)accept();});
}
holdStartupWhile(() => !host.value && !hostError.value);
</script>

<template>
  <AcornPageContent ref="page" :value="pageContent" :tabs="toolsSections" :active-tab="activeSection"
    tabs-label="Tools sections" @tabs-change-request="changeSection">
    <template #title-actions>
      <div v-if="host?.state === 'ready'" ref="titleActions"></div>
    </template>
    <template #default="{ tab }">
      <ToolsCatalogTable v-if="tab && host?.state === 'ready'" :ref="element => setCatalogTable(tab as ToolsSection, element as CatalogTable | null)" :key="JSON.stringify([contextKey,host.identity,host.permissions.manage,host.mainAgentId,tab])" :section="tab as ToolsSection" :active="activeSection === tab" :host-refreshing="accessRefreshing" :title-actions="titleActions" :repository="repository" :host="host" :context-key="contextKey" :target-label="context ? contextLabel(context) : 'Tenant'" :selected-tool-id="selectedToolId" :module-notice="moduleNotice" :module-notice-error="moduleNoticeError" :integration-notice="integrationNotice" :integration-connection="integration.connectionStatus" @open-integration="openIntegration" @create-chat="createChat" :mcp-notice="mcpNotice" :mcp-notice-error="mcpNoticeError" :hidden-mcp-ids="discovery.hiddenIds.value" :mcp-refreshing="discovery.refreshing.value||Boolean(mcp.view.value?.busy)" :mcp-recovery="Boolean(!mcp.view.value&&discovery.recovery.value)" @refresh-mcp="discovery.refresh" @select-tool="(tool, source, fallback) => $emit('select-tool', tool, source, fallback)" @tool-changed="$emit('tool-changed', $event)" @open-module="$emit('open-module', $event)" @retry-module-refresh="$emit('retry-module-refresh')" @open-mcp="openMcp" @browse-mcp="browseMcpCatalog"><template #workspace-controls><template v-if="accessError"><AcornText size="sm" role="alert"><p>{{accessError}}</p></AcornText><AcornButton variant="secondary" size="sm" :loading="accessRefreshing"><button type="button" data-workspace-access-retry :disabled="accessRefreshing || hostRead.unavailable.value" @click="retryAccess(true)">Retry workspace access</button></AcornButton></template><ToolsScopeAvailability v-if="tab==='tools'&&activeSection==='tools'" :scope="scope" :target-label="context?contextLabel(context):'Tenant'"/></template></ToolsCatalogTable>
      <AcornStack v-else-if="activeSection === tab">
        <div v-if="hostError || host?.state === 'verification-error'" class="tools-feedback">
          <div role="alert"><AcornHeading size="sm"><h3>Couldn’t verify Tools workspace</h3></AcornHeading><AcornText size="sm"><p>Try checking this workspace again.</p></AcornText></div>
          <AcornButton variant="secondary" size="sm"><button type="button" :disabled="hostRead.unavailable.value" @click="retryAccess()">Retry Tools workspace</button></AcornButton>
        </div>
        <AcornText v-else-if="host?.state === 'target-selection'" size="sm" role="status"><p>Choose a workspace to open Tools.</p></AcornText>
        <LoadingStatus view v-else :message="host?.state === 'provisioning' ? 'Preparing Tools workspace…' : 'Checking Tools workspace…'" />
      </AcornStack>
    </template>
  </AcornPageContent>
  <Teleport to="body"><AcornConfirmationDialog :open="integration.leaveOpen.value" :final-focus-element="integration.leaveReturn.value" @confirmation-action="integration.decide($event.detail.action==='confirm')"><section data-acorn-confirmation-dialog-content class="mcp-leave-dialog" @focus="focusLeaveAction"><header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Unsaved changes</h2></AcornHeading></header><div data-acorn-confirmation-dialog-body><AcornBox><AcornText size="sm"><p data-acorn-confirmation-dialog-message>Discard unsaved integration fields and the entered credential?</p></AcornText></AcornBox></div><footer class="tool-settings-actions"><AcornButton variant="secondary" size="sm"><button type="button" data-acorn-confirmation-dialog-cancel>Keep editing</button></AcornButton><AcornButton variant="destructive" size="sm"><button type="button" data-acorn-confirmation-dialog-confirm>Discard changes</button></AcornButton></footer></section></AcornConfirmationDialog></Teleport>
  <Teleport to="body"><AcornConfirmationDialog :open="discovery.confirmOpen.value" :final-focus-element="discovery.confirmReturn.value" @confirmation-action="$event.detail.action==='confirm'?discovery.confirmRemove():discovery.cancelRemove()"><section data-acorn-confirmation-dialog-content class="mcp-leave-dialog"><header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Remove MCP server?</h2></AcornHeading></header><div data-acorn-confirmation-dialog-body><AcornBox><AcornStack><AcornText size="sm"><p data-acorn-confirmation-dialog-message>Remove {{mcp.view.value?.server?.display_name}} and its saved credentials? Linked imported tools will be disabled for this tenant.</p></AcornText><AcornText v-if="mcp.dirty.value" size="sm"><p>Unsaved local settings and headers will also be discarded.</p></AcornText></AcornStack></AcornBox></div><footer class="tool-settings-actions"><AcornButton variant="secondary" size="sm"><button type="button" data-acorn-confirmation-dialog-cancel>Cancel</button></AcornButton><AcornButton variant="destructive" size="sm"><button type="button" data-acorn-confirmation-dialog-confirm>Remove server</button></AcornButton></footer></section></AcornConfirmationDialog></Teleport>
  <Teleport to="body"><AcornConfirmationDialog :open="mcp.leaveOpen.value" :final-focus-element="mcp.leaveReturn.value" @confirmation-action="mcp.decide($event.detail.action==='confirm')"><section data-acorn-confirmation-dialog-content class="mcp-leave-dialog" @focus="focusLeaveAction"><header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Unsaved changes</h2></AcornHeading></header><div data-acorn-confirmation-dialog-body><AcornBox><AcornText size="sm"><p data-acorn-confirmation-dialog-message>Discard the unsaved MCP settings and headers?</p></AcornText></AcornBox></div><footer class="tool-settings-actions"><AcornButton variant="secondary" size="sm"><button type="button" data-acorn-confirmation-dialog-cancel>Keep editing</button></AcornButton><AcornButton variant="destructive" size="sm"><button type="button" data-acorn-confirmation-dialog-confirm>Discard changes</button></AcornButton></footer></section></AcornConfirmationDialog></Teleport>
</template>
