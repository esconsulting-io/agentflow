<script setup lang="ts">
import {computed,nextTick,ref,useId,watch} from 'vue';
import {AcornButton,AcornPopover,AcornColorPicker,AcornFormField,AcornInput,AcornList,AcornListItem,AcornSelect,AcornStack,AcornTextArea} from '@es-agentflow/acorn-ui-vue';
import type {ColorPickerChangeRequestDetail,ColorPickerElement,SelectChangeRequestDetail,SelectElement} from '@es-agentflow/acorn-ui-vue';
import BrandRemoveAction from "./BrandRemoveAction.vue";
import AppIcon from "../AppIcon.vue";
import {AcornHeading,AcornText} from '../AcornTypography';
import {brandProfileDefault,brandProfileNodeError,brandProfileRecord,type BrandProfileNode} from '../../lib/brand-profile-schema';
const props=withDefaults(defineProps<{node:BrandProfileNode;value:unknown;path:string;disabled:boolean;readOnly?:boolean;depth?:number;showHeading?:boolean;compact?:boolean;listValue?:boolean}>(),{readOnly:false,depth:3,showHeading:true});
const emit=defineEmits<{change:[value:unknown]}>();
const rows=computed(()=>Array.isArray(props.value)?props.value:[]),children=computed(()=>Object.entries(props.node.fields??{}).map(([key,node])=>({key,node})));
const record=computed(()=>brandProfileRecord(props.value)?props.value:{}),error=computed(()=>brandProfileNodeError(props.node,props.value)),addButton=ref<HTMLButtonElement|null>(null);
const headingTag=computed(()=>`h${Math.min(props.depth,6)}`),scalar=computed(()=>props.value===null||props.value===undefined?'':String(props.value));
const colorRow=computed(()=>props.node.fields?.hex?.kind==='color');
const itemHasHeading=computed(()=>props.node.item?.kind==='object' && !props.node.item.fields?.hex);
const singleHeading=computed(()=>itemHasHeading.value && rows.value.length===1);
const fieldLayout=computed(()=>props.listValue
  ? {labelVisibility:'visually-hidden',layout:'vertical',width:'full'} as const
  : props.compact?{layout:'vertical',width:'full'} as const:{});
const colorId=useId();
const picking=ref(false);
const listItemKeys=ref<number[]>([]);
let nextListItemKey=0;
watch(() => rows.value.length, (length) => {
  listItemKeys.value=Array.from({length}, (_, index) => listItemKeys.value[index] ?? nextListItemKey++);
}, {immediate:true});
const rowElements=new Map<number,HTMLElement>();
function rowRef(element:HTMLElement|null,index:number){if(element)rowElements.set(index,element);else rowElements.delete(index);}
function change(value:unknown){if(!props.disabled&&!props.readOnly)emit('change',value);}
function text(event:Event){const value=(event.target as HTMLInputElement).value;change(props.node.nullable&&value===''?null:value);}
function number(event:Event){const input=event.target as HTMLInputElement;change(input.value===''&&props.node.nullable?null:input.valueAsNumber);}
function select(event:CustomEvent<SelectChangeRequestDetail>){const value=String(event.detail.value??'brand-none');(event.currentTarget as SelectElement).value=value;change(value==='brand-none'?null:value);}
function selectColor(event: CustomEvent<ColorPickerChangeRequestDetail>) {
  const { value } = event.detail;
  if (props.disabled || props.readOnly || value === null) return;
  (event.currentTarget as ColorPickerElement).value = value;
  change(value);
  picking.value=false;
}
function editChild(key:string,value:unknown){change({...record.value,[key]:value});}
function editRow(index:number,value:unknown){change(rows.value.map((row,i)=>i===index?value:row));}
async function add(){const index=rows.value.length;if(index>=(props.node.maxItems??Infinity))return;change([...rows.value,brandProfileDefault(props.node.item!)]);await nextTick();const row=rowElements.get(index);if(!props.disabled&&row?.isConnected)row.focus();}
async function remove(index: number) {
  if (props.disabled || props.readOnly || rows.value.length <= (props.node.minItems ?? 0)) return;
  listItemKeys.value.splice(index, 1);
  change(rows.value.filter((_, i) => i !== index));
  await nextTick();
  if (document.activeElement === document.body) addButton.value?.focus({preventScroll:true});
}
const optionLabel=(value:string)=>/^h[123]$/.test(value)?`Heading ${value.slice(1)}`:value==='title'?'Title case':value[0]!.toUpperCase()+value.slice(1);
</script>
<template>
 <AcornStack v-if="node.kind==='object'||node.kind==='list'" :role="node.kind==='list'?'group':undefined" :aria-label="node.kind==='list'?path:undefined">
  <AcornHeading v-if="showHeading && !colorRow && !singleHeading" size="sm"><component :is="headingTag">{{node.kind==='list'?node.label:path}}</component></AcornHeading>
  <AcornText v-if="error" role="alert"><p>{{error}}</p></AcornText>
  <div v-if="node.kind==='object' && colorRow" class="color-fields">
    <div v-for="child in children" :key="child.key" :class="child.key">
      <BrandProfileField compact :node="child.node" :value="record[child.key]" :path="child.node.label" :depth="depth+1" :disabled="disabled" :read-only="readOnly" @change="editChild(child.key,$event)" />
    </div>
  </div>
  <template v-else-if="node.kind==='object'"><BrandProfileField v-for="child in children" :key="child.key" :node="child.node" :value="record[child.key]" :path="child.node.kind==='list' ? path+' · '+child.node.label : child.node.label" :depth="depth+1" :disabled="disabled" :read-only="readOnly" @change="editChild(child.key,$event)" /></template>
  <template v-else>
   <AcornText v-if="!rows.length" size="sm" tone="secondary"><p>None yet.</p></AcornText>
   <AcornList v-else>
    <ul class="brand-rows" :aria-label="path">
      <li v-for="(row,index) in rows" :key="listItemKeys[index]">
        <div :ref="element=>rowRef(element as HTMLElement|null,index)" role="group" :aria-label="path+' '+(index+1)" tabindex="-1">
          <AcornListItem :alignment="!itemHasHeading && node.item!.kind==='object' ? 'start' : 'center'">
            <AcornHeading v-if="itemHasHeading" size="sm"><component :is="'h'+Math.min(depth+1,6)">{{singleHeading ? node.label : node.item!.label+' '+(index+1)}}</component></AcornHeading>
            <BrandProfileField v-else :list-value="node.item!.kind!=='object'" :node="node.item!" :value="row" :path="node.item!.label+' '+(index+1)" :depth="depth+1" :disabled="disabled" :read-only="readOnly" @change="editRow(index,$event)" />
            <BrandRemoveAction v-if="!readOnly" slot="actions"
              :label="'Remove '+node.item!.label.toLowerCase()+' '+(index+1)"
              :disabled="disabled||rows.length<=(node.minItems??0)" @remove="remove(index)" />
          </AcornListItem>
          <BrandProfileField v-if="itemHasHeading" :show-heading="false" :node="node.item!" :value="row" :path="path+' '+(index+1)" :depth="depth+1" :disabled="disabled" :read-only="readOnly" @change="editRow(index,$event)" />
        </div>
      </li>
    </ul>
   </AcornList>
   <div v-if="!readOnly"><AcornButton variant="secondary" size="sm"><button ref="addButton" type="button" :disabled="disabled||rows.length>=(node.maxItems??Infinity)" @click="add"><AppIcon name="action.add" data-acorn-button-icon="start" />Add {{node.item!.label.toLowerCase()}}</button></AcornButton></div>
  </template>
 </AcornStack>
 <AcornStack v-else-if="node.kind==='color'" class="color-control">
  <AcornText size="md" weight="medium"><span>{{ path }}</span></AcornText>
  <AcornPopover controlled :open="picking" placement="bottom-end" @popover-open-change="picking=$event.detail.open">
   <AcornButton class="color-trigger" variant="secondary" size="md">
    <button type="button" data-acorn-popover-trigger :aria-label="'Color '+scalar" :disabled="disabled||readOnly">
     <AppIcon name="chart.marker.circle" data-acorn-button-icon="start" :style="{color:scalar,fill:'currentColor'}"/>{{scalar}}
    </button>
   </AcornButton>
   <div class="color-editor" data-acorn-popover-content aria-label="Edit color" hidden>
    <AcornColorPicker v-if="picking" mode="any" :value="scalar" controlled size="sm" @color-picker-change-request="selectColor">
     <label :for="colorId" class="sr-only">{{ path }}</label>
     <input :id="colorId" data-acorn-color-picker-control :disabled="disabled||readOnly"/>
    </AcornColorPicker>
   </div>
  </AcornPopover>
 </AcornStack>
 <AcornFormField v-else-if="node.kind==='select'" v-bind="fieldLayout" :label="path" :error-message="error"><AcornSelect controlled :value="value===null||value===undefined?'brand-none':String(value)" @select-change-request="select"><select data-acorn-select-control :disabled="disabled||readOnly" :aria-invalid="error?'true':undefined"><option v-if="node.nullable" value="brand-none">Not specified</option><option v-for="option in node.choices" :key="option" :value="option">{{optionLabel(option)}}</option></select></AcornSelect></AcornFormField>
 <AcornInput v-else-if="node.kind==='integer'"><AcornFormField v-bind="fieldLayout" :label="path" :error-message="error"><input type="number" :value="typeof value==='number'&&Number.isFinite(value)?value:''" :min="node.min" :max="node.max" step="1" :disabled="disabled||readOnly" :aria-invalid="error?'true':undefined" @input="number" /></AcornFormField></AcornInput>
 <AcornTextArea v-else-if="node.multiline"><AcornFormField v-bind="fieldLayout" :label="path" :error-message="error" layout="vertical"><textarea :placeholder="readOnly ? undefined : node.placeholder" :value="scalar" :maxlength="node.maxLength" :disabled="disabled||readOnly" :aria-invalid="error?'true':undefined" :rows="compact?2:5" @input="text" /></AcornFormField></AcornTextArea>
 <AcornInput v-else><AcornFormField v-bind="fieldLayout" :label="path" :error-message="error"><input type="text" :inputmode="node.http?'url':undefined" :placeholder="readOnly ? undefined : node.placeholder" :value="scalar" :maxlength="node.maxLength" :disabled="disabled||readOnly" :aria-invalid="error?'true':undefined" autocomplete="off" @input="text" /></AcornFormField></AcornInput>
</template>

<style scoped>
.color-control { --acorn-stack-gap:var(--acorn-form-field-row-gap); } .color-editor {inline-size:min(22rem,calc(100vw - 2rem));}
.color-trigger,.color-trigger button {inline-size:100%;}
.color-trigger button {min-block-size:var(--acorn-form-control-md-min-block-size);}
.brand-rows > li + li {border-block-start:1px solid var(--acorn-app-border-color);margin-block-start:var(--acorn-space-md);padding-block-start:var(--acorn-space-md);}
.color-fields {display:grid;grid-template-columns:minmax(0,1fr) 7rem;gap:var(--acorn-space-md);}
.color-fields > div {min-inline-size:0;}
.role,.description {grid-column:1/-1;}
@container (max-width:19rem) {
 .color-fields {grid-template-columns:minmax(0,1fr);}
}
@container (min-width:32rem) {
 .color-fields {grid-template-columns:minmax(0,1fr) minmax(0,2fr) 7rem;}
 .role {grid-column:auto;}
}
</style>
