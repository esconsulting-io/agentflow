<script setup lang="ts">
import {computed,nextTick,onBeforeUnmount,ref,shallowRef,watch} from 'vue';
import {AcornButton,AcornConfigurationForm,AcornForm,AcornInformationList,AcornStack} from '@es-agentflow/acorn-ui-vue';
import type {ConfigurationChangeDetail,ConfigurationFormConfiguration} from '@es-agentflow/acorn-ui-vue';
import {AcornHeading,AcornText} from '../AcornTypography';
import LoadingStatus from '../LoadingStatus.vue';
import {KbAvailabilitySessionError} from '../../lib/kb-availability';
import {kbConfigurationDraft,kbConfigurationKeys,type KbConfigurationRepository,type KbConfigurationSnapshot} from '../../lib/kb-configuration';
import {kbConfigurationIcons,kbConfigurationAnimations} from '../../lib/kb-configuration-options';
import {withRequiredLabels} from '../../lib/required-label';
import type {KbConfigurationActivity} from '../../lib/kb-configuration-activity';
const props=defineProps<{id:string;repository:KbConfigurationRepository;activity:KbConfigurationActivity;contextKey:string;targetLabel:string;busy:boolean}>();
const emit=defineEmits<{refresh:[]}>();
const record=shallowRef<KbConfigurationSnapshot|null>(null),phase=ref<'loading'|'ready'|'error'>('loading'),heading=ref<HTMLElement|null>(null),form=ref<HTMLFormElement|null>(null);let alive=true,request:AbortController|null=null;
const entry=computed(()=>props.activity.entries.value.find(entry=>entry.contextKey===props.contextKey&&entry.before.detail.id===props.id));
const editing=computed(()=>entry.value&&['draft','rejected','conflict','forbidden','uncertain','pending'].includes(entry.value.phase));
const canEdit=computed(()=>entry.value&&!entry.value.checking&&['draft','rejected'].includes(entry.value.phase)&&!props.busy);
const changed=computed(()=>entry.value&&JSON.stringify(entry.value.draft)!==JSON.stringify(kbConfigurationDraft(entry.value.before)));
const configuration=shallowRef<ConfigurationFormConfiguration>({fields:[],values:{},defaults:{}});
function definition():ConfigurationFormConfiguration{
 const fields:ConfigurationFormConfiguration['fields'][number][]=[{key:'description',label:'Description',kind:'multiline'},{key:'group',label:'Group',kind:'text'},{key:'tags',label:'Tags',kind:'multiline',helpText:'One tag per line.'},{key:'icon',label:'Icon',kind:'select',options:kbConfigurationIcons.map(value=>({value,label:value}))},{key:'icon_color',label:'Icon color',kind:'text'},{key:'animation_type',label:'Icon animation',kind:'select',options:kbConfigurationAnimations.map(value=>({value,label:value.replaceAll('_',' ')}))},{key:'chunk_size',label:'Chunk size',kind:'text',helpText:'Leave blank for auto sizing, or use 100–10,000 characters.'},{key:'overlap_percentage',label:'Chunk overlap fraction',kind:'text',helpText:'A fraction from 0 up to, but not including, 1. Saving does not reindex content.'}];
 if((entry.value?.before.sourceType??record.value?.sourceType)==='website')fields.push({key:'website_url',label:'Website URL',kind:'text',required:true},{key:'max_crawl_depth',label:'Maximum depth',kind:'text',helpText:'A whole number from 0 to 10.'},{key:'max_crawl_pages',label:'Maximum pages',kind:'text',helpText:'A whole number from 1 to 100.'},{key:'crawl_delay',label:'Crawl delay (seconds)',kind:'text',helpText:'A number from 0 to 10.'},{key:'include_patterns',label:'Include URL patterns',kind:'multiline',helpText:'One pattern per line. Clear all lines to remove the filter.'},{key:'exclude_patterns',label:'Exclude URL patterns',kind:'multiline',helpText:'One pattern per line. Commas within a pattern are preserved.'});
 const draft=entry.value?.draft??(record.value?kbConfigurationDraft(record.value):null),saved=entry.value?kbConfigurationDraft(entry.value.before):draft;
 return{fields,values:Object.fromEntries(fields.map(field=>[field.key,draft?.[field.key as keyof typeof draft]??''])),defaults:Object.fromEntries(fields.map(field=>[field.key,saved?.[field.key as keyof typeof saved]??'']))};
}
// Acorn owns the mounted field values. Seed once per retained draft, rather than rebuilding inputs on each keystroke.
watch([()=>entry.value?.key,()=>entry.value?.before.sourceType??record.value?.sourceType],()=>{configuration.value=withRequiredLabels(definition());},{immediate:true});
const current=computed(()=>entry.value?.phase==='resolved'?record.value:entry.value?.current??record.value);
const rows=computed(()=>current.value?kbConfigurationKeys.filter(key=>current.value?.sourceType==='website'||!['website_url','max_crawl_depth','max_crawl_pages','crawl_delay','include_patterns','exclude_patterns'].includes(key)).map(key=>({key,label:configuration.value.fields.find(field=>field.key===key)?.label??key,value:current.value!.values[key]})):[]);
async function restoreFocus(){await nextTick();if(alive&&document.activeElement===document.body)heading.value?.focus({preventScroll:true});}
async function load(){
 if(!alive||props.activity.retired.value)return;request?.abort();const current=request=new AbortController(),repository=props.repository,id=props.id;phase.value='loading';
 try{const value=await repository.read(id,current.signal);if(!alive||current!==request||current.signal.aborted)return;if(!props.activity.observe(value.detail.owner)){record.value=null;return;}record.value=value;if(entry.value&&!['draft','pending','resolved'].includes(entry.value.phase))await props.activity.check(entry.value.key,repository,props.contextKey);phase.value='ready';}
 catch(error){if(!alive||current!==request||current.signal.aborted)return;if(error instanceof KbAvailabilitySessionError){props.activity.retire();record.value=null;return;}phase.value='error';}
 finally{if(request===current)request=null;}
 await restoreFocus();
}
async function begin(){if(!record.value?.canSave||props.busy||phase.value!=='ready')return;props.activity.begin(props.contextKey,props.targetLabel,record.value);await nextTick();form.value?.querySelector<HTMLElement>('textarea,input,select')?.focus();}
function edit(detail:ConfigurationChangeDetail){if(!entry.value||!canEdit.value)return;const draft={...entry.value.draft};for(const key of kbConfigurationKeys){const value=detail.values[key];if(typeof value==='string')draft[key]=value;}props.activity.edit(entry.value.key,draft);}
async function save(){if(!entry.value||!canEdit.value)return;await props.activity.save(entry.value.key,props.repository,props.contextKey);await nextTick();const key=Object.keys(entry.value?.errors??{})[0];if(key)form.value?.querySelector<HTMLElement>(`[name="${key}"]`)?.focus();else await restoreFocus();}
async function discard(){if(entry.value)props.activity.discard(entry.value.key);await restoreFocus();}
async function check(adopt=false){if(!entry.value)return;if(adopt)await props.activity.adopt(entry.value.key,props.repository,props.contextKey);else await props.activity.check(entry.value.key,props.repository,props.contextKey);await restoreFocus();}
watch(()=>entry.value?.current,value=>{if(value){record.value=value;if(entry.value?.phase==='accepted')emit('refresh');}});
watch(()=>props.activity.retired.value,ended=>{if(ended){request?.abort();record.value=null;}},{flush:'sync'});
watch([()=>props.repository,()=>props.id,()=>props.contextKey],()=>{record.value=null;void load();},{immediate:true});
onBeforeUnmount(()=>{alive=false;request?.abort();});
</script>
<template><section aria-label="Knowledge base configuration"><AcornStack>
 <AcornHeading size="sm"><h3 ref="heading" tabindex="-1">Last checked configuration</h3></AcornHeading>
 <AcornText size="sm"><p>Save settings for {{targetLabel}}. Indexing and crawl changes take effect after a separate reindex or refresh.</p></AcornText>
 <AcornText v-if="activity.retired.value"><p>Reopen the workspace to load configuration.</p></AcornText><LoadingStatus v-else-if="phase==='loading'" message="Loading current configuration…" /><AcornText v-else-if="phase==='error'" role="alert"><p>Couldn’t verify saved configuration and authority. Your retained draft has not been sent again.</p></AcornText>
 <template v-if="current&&!activity.retired.value">
  <AcornText v-if="!current.canSave" size="sm"><p>Current edit authority in the owning context is required to save configuration.</p></AcornText>
  <AcornText v-if="current.requiresReindex||current.requiresRefresh" role="status"><p>Saved settings require {{current.requiresReindex?'reindexing':'a refresh'}}. Existing indexed content has not been updated by this save.</p></AcornText>
  <AcornInformationList><dl><div v-for="row in rows" :key="row.key"><dt>{{row.label}}</dt><dd>{{Array.isArray(row.value)?row.value.join(', ')||'None':row.value===null?row.key==='chunk_size'?'Auto sizing':'Not set':row.value||'Empty'}}</dd></div></dl></AcornInformationList>
  <AcornText v-if="entry" :role="['uncertain','conflict','forbidden','rejected'].includes(entry.phase)?'alert':'status'"><p>{{entry.message}}</p></AcornText><AcornText v-if="entry?.readbackError" role="alert"><p>{{entry.readbackError}}</p></AcornText>
  <AcornForm v-if="editing&&entry" layout="vertical" control-size="sm"><form data-acorn-settings-widths ref="form" novalidate @submit.prevent="save"><fieldset :disabled="!canEdit||phase!=='ready'" class="kb-configuration-controls"><legend>Configuration draft</legend><AcornConfigurationForm :configuration="configuration" mode="edit" :field-errors="entry.errors" @configuration-change="edit" /></fieldset><div class="kb-configuration-actions"><AcornButton variant="secondary" size="sm"><button type="button" :disabled="!canEdit" @click="discard">Discard draft</button></AcornButton><AcornButton variant="primary" size="sm"><button type="submit" :disabled="!canEdit||phase!=='ready'||!changed">Save configuration</button></AcornButton></div></form></AcornForm>
 </template>
 <div v-if="!activity.retired.value" class="kb-configuration-actions"><AcornButton variant="secondary" size="sm"><button type="button" :disabled="phase==='loading'||entry?.phase==='pending'||entry?.checking" @click="load">Refresh saved configuration</button></AcornButton><AcornButton v-if="current?.canSave&&!editing" variant="secondary" size="sm"><button type="button" :disabled="phase!=='ready'||busy||activity.blocked(contextKey,id)" @click="begin">Edit configuration</button></AcornButton><AcornButton v-if="entry&&!['draft','pending','resolved'].includes(entry.phase)" variant="secondary" size="sm" :loading="entry.checking"><button type="button" :disabled="entry.checking" @click="check()">Check current values</button></AcornButton><AcornButton v-if="entry?.current&&['uncertain','conflict','forbidden'].includes(entry.phase)" variant="secondary" size="sm"><button type="button" :disabled="entry.checking" @click="check(true)">Use current values and discard draft</button></AcornButton></div>
</AcornStack></section></template>
<style scoped>.kb-configuration-controls{display:contents}.kb-configuration-actions{display:flex;flex-wrap:wrap;gap:var(--acorn-space-sm)}</style>
