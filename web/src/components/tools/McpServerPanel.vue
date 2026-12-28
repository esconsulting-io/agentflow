<script setup lang="ts">
import DrawerPaneLayout from '../DrawerPaneLayout.vue';
import DrawerCompanionPanel from '../DrawerCompanionPanel.vue';
import DrawerRegion from '../DrawerRegion.vue';
import DrawerSaveViewport from '../settings/DrawerSaveViewport.vue';
import DrawerDeleteMenu from '../DrawerDeleteMenu.vue';
import CreateDrawer from '../CreateDrawer.vue';
import SettingsSection from "../settings/SettingsSection.vue";
import {computed,nextTick,ref,shallowRef,watch} from 'vue';
import type {Component} from 'vue';
import { AcornTooltip, AcornButton,AcornConfigurationForm,AcornContentSection,AcornForm,AcornInformationList,AcornLoadingIndicator,AcornPanel,AcornStack,AcornSwitch} from '@es-agentflow/acorn-ui-vue';
import type {AcornConfigurationFormRef,ConfigurationChangeDetail,ConfigurationFormConfiguration} from '@es-agentflow/acorn-ui-vue';
import {AcornHeading,AcornText} from '../AcornTypography';
import type {McpEditorView} from '../../composables/useMcpSettings';
import {mcpAuthReady,mcpCredentialScopeLabel,mcpIconPayload,mcpSettingsReady} from '../../lib/mcp-settings';
import {toolsActiveElement} from '../../lib/tools-focus';
import UnsavedChangesFooter from '../settings/UnsavedChangesFooter.vue';
import AppIcon from '../AppIcon.vue';
import {appFieldIcon} from '../../lib/icons';
import {withRequiredLabels} from '../../lib/required-label';
import McpHeaderRows from './McpHeaderRows.vue';
import McpOauthConnection from './McpOauthConnection.vue';
import McpToolsSection from './McpToolsSection.vue';
import type {McpDiscoveryView,McpSelfStatus} from '../../composables/useMcpDiscovery';
import type {ToolsOperationContext,ToolsRepository} from '../../lib/tools-repository';
import type { ScopeRefResponse as ScopeRef } from '@es-agentflow/sdk';
const props=defineProps<{view:McpEditorView;editable:boolean;discovery:McpDiscoveryView|null;canTest:boolean;canRemove:boolean;oauth:{context:ToolsOperationContext;repository:ToolsRepository;target:ScopeRef|null;returnTo:string}|null}>();
const emit=defineEmits<{testConnection:[];retryTools:[];reconcile:[];self:[status:McpSelfStatus];remove:[source:HTMLElement];oauthBusy:[value:boolean];change:[values:Record<string,string|boolean>];header:[index:number,field:'name'|'value',value:string];addHeader:[];removeHeader:[index:number];create:[];save:[];clear:[];refresh:[];close:[origin:HTMLElement|undefined]}>();
const form=ref<AcornConfigurationFormRef|null>(null);
const heading=ref<HTMLHeadingElement|null>(null),configuration=shallowRef<ConfigurationFormConfiguration>({fields:[],values:{},defaults:{}});
const createDrawer=ref<InstanceType<typeof CreateDrawer>|null>(null);
const creating=computed(()=>props.view.mode==='create');
const surface=computed<Component>(()=>creating.value?CreateDrawer:AcornPanel);
const locked=computed(()=>!props.editable||Boolean(props.view.busy||props.view.journal));
const ready=computed(()=>mcpSettingsReady(props.view.draft,props.view.mode==='create'));
const dirty=computed(()=>JSON.stringify(props.view.draft)!==props.view.baseline||props.view.headers.some(row=>row.name||row.value));
const saving=computed(()=>props.view.busy==='server'||props.view.busy==='credentials');
const authLabel=computed(()=>({none:'No auth',static_headers:'HTTP headers',oauth:'OAuth'}[props.view.server?.auth_type??props.view.draft.auth]));
const iconPreview=computed(()=>{try{return mcpIconPayload(props.view.draft.icon);}catch{return null;}});
watch(()=>[props.view.identity,props.view.mode,props.view.draft],()=>{const create=props.view.mode==='create',draft=props.view.draft;const fields:ConfigurationFormConfiguration['fields']=[{key:'displayName',kind:'text',label:create?'Name':'Display name',helpText:'Use a name without leading or trailing spaces.',required:true},{key:'icon',kind:'text',label:'Icon',helpText:'Use a public HTTPS image URL or up to 16 inline characters.'},{key:'endpointUrl',kind:'text',label:'Endpoint URL',helpText:'Use an HTTPS URL without leading or trailing spaces.',required:true},{key:'description',kind:'multiline',label:'Description'},...(create?[{key:'auth',kind:'select' as const,label:'Auth',options:[{value:'none',label:'No auth'},{value:'static_headers',label:'HTTP headers'},{value:'oauth',label:'OAuth'}],required:true}]:[])];const values=Object.fromEntries(fields.map(field=>[field.key,draft[field.key as keyof typeof draft] as string]));configuration.value=withRequiredLabels({fields:fields.map(field=>({...field,width:create?(field.kind==='select'?'fit-content' as const:'full' as const):undefined,icon:appFieldIcon(field.key==='description'?'field.description':field.key==='auth'?'field.auth':'field.name')})),values,defaults:{...values}});},{immediate:true});
const fieldErrors=computed(()=>{
 const errors:Record<string,string>={},draft=props.view.draft;
 if(draft.displayName&&draft.displayName.trim()!==draft.displayName)errors.displayName='Remove leading or trailing spaces.';
 if(draft.endpointUrl){try{if(draft.endpointUrl.trim()!==draft.endpointUrl||new URL(draft.endpointUrl).protocol!=='https:')errors.endpointUrl='Enter an HTTPS URL without leading or trailing spaces.';}catch{errors.endpointUrl='Enter a valid HTTPS URL.';}}
 if(props.view.field&&props.view.error)errors[props.view.field]=props.view.error;
 return errors;
});
watch(()=>[props.view.field,props.view.error],async()=>{if(!props.view.field||!props.view.error)return;await nextTick();form.value?.element?.querySelector<HTMLElement>('[name="'+props.view.field+'"]')?.focus();});
function changed(event:ConfigurationChangeDetail){
 const values:Record<string,string|boolean>={};
 for(const [key,value] of Object.entries(event.values))if(typeof value==='string'||typeof value==='boolean')values[key]=value;
 emit('change',values);
}
const testOpen = ref(false);
const testSource = ref<HTMLElement | null>(null);
watch(() => props.view.identity, () => { testOpen.value = false; });
function runTest(source: HTMLElement) {
 testSource.value = source;
 testOpen.value = true;
 emit('testConnection');
}
function testReturn() {
 return testSource.value?.matches(':disabled') ? heading.value : testSource.value;
}
function close(){emit('close',toolsActiveElement()??undefined);}
defineExpose({testOpen,focusHeading:()=>creating.value?createDrawer.value?.focusHeading():heading.value?.focus({preventScroll:true}),requestClose:close});
</script>
<template>
 <DrawerPaneLayout :id="creating ? undefined : 'mcp-server-panel'" :open="testOpen"
   label="MCP settings" companion-label="Connection test" @close="testOpen = false" @close-drawer="close">
 <component :is="surface" ref="createDrawer" :id="creating ? 'mcp-server-panel' : undefined"
  v-bind="creating ? {
    open: true, title: 'New MCP', headingId: 'create-mcp-heading', formId: 'mcp-server-form',
    submitLabel: 'Create MCP', submitVisible: false, closeAriaLabel: 'Close MCP settings',
    closeDisabled: Boolean(view.busy), initialFocus: null, returnFocus: view.source,
  } : { bodyScroll: 'content', label: 'MCP settings', dismissAction: 'close', dismissLabel: 'Close MCP settings' }"
  @close="close" @panel-dismiss-request="close">
  <AcornHeading v-if="!creating" slot="header" size="sm" class="mcp-panel-heading"><h2 ref="heading" class="mcp-panel-title" tabindex="-1">{{view.server?.display_name}}</h2></AcornHeading>
  <DrawerDeleteMenu v-if="view.mode==='manage'" slot="actions" label="Remove server"
   :disabled-reason="canRemove ? undefined : view.busy ? 'Wait for the current operation to finish.' : 'Removing this server is unavailable in this workspace.'"
   @select="emit('remove', $event)" />
  <DrawerSaveViewport>
  <component :is="creating ? 'div' : DrawerRegion"><AcornStack>
   <AcornText v-if="view.error" size="sm" role="alert"><p>{{view.error}}</p></AcornText><AcornText v-if="view.message" size="sm" role="status"><p>{{view.message}}</p></AcornText>

   <AcornInformationList><dl><div><dt><span class="mcp-fact-label"><AppIcon name="field.server-id" />Server ID</span></dt><dd>{{view.draft.name||'Generated from Name'}}</dd></div><div v-if="view.mode==='manage'"><dt><span class="mcp-fact-label"><AppIcon name="field.auth" />Auth</span></dt><dd>{{authLabel}}</dd></div><div><dt><span class="mcp-fact-label"><AppIcon name="field.scope" />Credential scope</span></dt><dd>{{mcpCredentialScopeLabel(view.draft.auth,view.draft.defaultScope)}}</dd></div></dl></AcornInformationList>
   <SettingsSection title="Server settings" :variant="creating ? 'form' : 'card'"><AcornForm :layout="creating ? 'vertical' : 'horizontal'" control-size="md" :appearance="creating ? 'standard' : 'quiet'"><form :data-acorn-settings-widths="creating ? null : ''" id="mcp-server-form" @submit.prevent="view.mode==='create'?emit('create'):emit('save')"><fieldset class="agent-form-fields" :disabled="locked"><legend class="sr-only">MCP server settings</legend>
    <AcornSwitch v-if="view.mode==='manage'&&view.server" size="sm"><input id="mcp-server-enabled" type="checkbox" role="switch" :checked="mcpAuthReady(view.server)&&view.draft.status==='active'" :disabled="locked||!mcpAuthReady(view.server)" @change="emit('change',{enabled:($event.target as HTMLInputElement).checked})"/><label for="mcp-server-enabled">Enabled</label></AcornSwitch>
    <AcornConfigurationForm ref="form" :configuration="configuration" :field-errors="fieldErrors" mode="edit" :layout="creating ? 'sectioned' : 'details'" @configuration-change="changed"/>
    <span v-if="iconPreview" aria-label="Icon preview"><img v-if="iconPreview.includes('://')" :src="iconPreview" alt="" width="24" height="24"/><AcornText v-else size="sm"><span>{{iconPreview}}</span></AcornText></span>
    <McpHeaderRows v-if="view.mode==='create'&&view.draft.auth==='static_headers'" :rows="view.headers" :disabled="locked" :show-errors="Boolean(view.error&&!view.field&&/header/i.test(view.error))" @change="(index,field,value)=>emit('header',index,field,value)" @add="emit('addHeader')" @remove="emit('removeHeader',$event)"/>
   </fieldset></form></AcornForm></SettingsSection>
   <AcornText v-if="view.mode==='manage'&&view.server&&!mcpAuthReady(view.server)" size="sm"><p>Save organization credentials before enabling this server.</p></AcornText>
   <SettingsSection v-if="view.mode==='manage'&&view.server?.auth_type==='static_headers'" title="Organization credentials">
    <AcornText size="sm"><p>{{view.server.credentials.some(item=>item.credential_scope==='tenant'&&item.status==='active')?'Saved credentials are available. Enter headers to replace them.':'Enter the headers required by this server.'}}</p></AcornText>
    <AcornForm layout="horizontal" control-size="md" appearance="quiet"><form data-acorn-settings-widths id="mcp-credentials-form" @submit.prevent="emit('save')"><fieldset class="agent-form-fields" :disabled="locked"><legend class="sr-only">MCP static headers</legend><McpHeaderRows :rows="view.headers" :disabled="locked" :show-errors="Boolean(view.error&&!view.field&&/header/i.test(view.error))" @change="(index,field,value)=>emit('header',index,field,value)" @add="emit('addHeader')" @remove="emit('removeHeader',$event)"/></fieldset></form></AcornForm>
   </SettingsSection>
   <McpOauthConnection v-if="view.mode==='manage'&&view.server?.auth_type==='oauth'&&oauth" :key="view.server.id" v-bind="oauth" :server="view.server" :blocked="locked||JSON.stringify(view.draft)!==view.baseline" :reauth="discovery?.reauthScope==='user'" @self="emit('self',$event)" @busy="emit('oauthBusy',$event)"/>
   <McpToolsSection v-if="view.mode==='manage'&&view.server&&discovery" part="saved" :testing="testOpen" :view="discovery" :can-test="canTest" :reported-imports="view.server.imported_tool_count" @test="runTest" @retry="emit('retryTools')" @reconcile="emit('reconcile')"/>
   <AcornText v-if="view.busy==='delete'" size="sm" role="status"><p>Removing server…</p></AcornText>
   <template v-if="view.busy&&!['oauth','test','delete'].includes(view.busy)"><AcornLoadingIndicator aria-hidden="true"/><AcornText size="sm" role="status"><p>{{view.busy==='refresh'?'Checking saved MCP settings…':view.busy==='credentials'?'Saving credentials…':view.busy==='create'?'Creating MCP server…':'Saving MCP server…'}}</p></AcornText></template>
   <AcornButton v-if="view.journal&&!view.busy" variant="secondary" size="sm"><button type="button" @click="emit('refresh')">Check saved MCP settings</button></AcornButton>
  </AcornStack></component>
    <template #save-bar>
      <UnsavedChangesFooter v-if="view.mode!=='create'" placement="drawer" :visible="dirty||saving||Boolean(view.journal)" form="mcp-server-form" :busy="saving" :disabled="locked||!ready" :clear-disabled="locked" :save-reason="!editable?'MCP settings are read-only in this workspace.':view.journal?'Check the saved MCP settings before saving.':!ready?'Enter a display name and valid HTTPS endpoint URL.':undefined" :clear-reason="!editable?'MCP settings are read-only in this workspace.':view.busy?'Wait for the current operation to finish.':undefined" :return-focus="heading" @clear="emit('clear')"/>
    </template>
  </DrawerSaveViewport>
  <template v-if="creating" #footer-actions>
    <AcornTooltip><AcornButton variant="primary" size="sm" :loading="view.busy==='create'||view.busy==='server'"><button type="submit" form="mcp-server-form" :disabled="editable && (locked || !ready)" :aria-disabled="!editable ? 'true' : undefined">Create MCP</button></AcornButton><template #content><span>{{ !editable ? 'MCP settings are read-only in this workspace.' : '' }}</span></template></AcornTooltip>
  </template>
  </component>
  <template v-if="!creating" #companion="{ compact }">
    <DrawerCompanionPanel id="mcp-connection-test" :open="testOpen" :compact="compact"
      title="Connection test" :return-focus="testReturn" @close="testOpen = false">
      <DrawerRegion v-if="discovery && view.server && testOpen">
        <McpToolsSection part="test" :view="discovery" :can-test="false" :reported-imports="view.server.imported_tool_count"
          @retry="emit('retryTools')" @reconcile="emit('reconcile')" />
      </DrawerRegion>
    </DrawerCompanionPanel>
  </template>
 </DrawerPaneLayout>
</template>

<style scoped>
.mcp-fact-label { display: inline-flex; align-items: center; gap: var(--acorn-space-xs); }
</style>
