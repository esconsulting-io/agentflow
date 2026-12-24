<script setup lang="ts">
import {computed,nextTick,ref,useId,watch} from 'vue';
import {AcornBox,AcornButton,AcornColorPicker,AcornFormField,AcornInput,AcornList,AcornListItem,AcornSelect,AcornStack,AcornTextArea} from '@es-agentflow/acorn-ui-vue';
import type {ColorPickerChangeRequestDetail,ColorPickerElement,SelectChangeRequestDetail,SelectElement} from '@es-agentflow/acorn-ui-vue';
import {AcornHeading,AcornText} from '../AcornTypography';
import {brandProfileDefault,brandProfileNodeError,brandProfileRecord,type BrandProfileNode} from '../../lib/brand-profile-schema';
const props=withDefaults(defineProps<{node:BrandProfileNode;value:unknown;path:string;disabled:boolean;readOnly?:boolean;depth?:number;showHeading?:boolean;listItems?:boolean}>(),{readOnly:false,depth:3,showHeading:true});
const emit=defineEmits<{change:[value:unknown]}>();
const rows=computed(()=>Array.isArray(props.value)?props.value:[]),children=computed(()=>Object.entries(props.node.fields??{}).map(([key,node])=>({key,node})));
const record=computed(()=>brandProfileRecord(props.value)?props.value:{}),error=computed(()=>brandProfileNodeError(props.node,props.value)),addButton=ref<HTMLButtonElement|null>(null);
const headingTag=computed(()=>`h${Math.min(props.depth,6)}`),scalar=computed(()=>props.value===null||props.value===undefined?'':String(props.value));
const required=computed(()=>!props.readOnly&&!props.node.nullable&&!props.node.optional&&(props.node.kind==='integer'||props.node.kind==='text'&&(props.node.minLength??0)>0));
const fieldLabel=computed(()=>required.value?`${props.path} (required)`:props.path);
const colorId=useId();
const colorChoices=computed(()=>[{value:scalar.value}]);
const listItemKeys=ref<number[]>([]);
let nextListItemKey=0;
watch(() => rows.value.length, (length) => {
  if (!props.listItems) return;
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
}
function editChild(key:string,value:unknown){change({...record.value,[key]:value});}
function editRow(index:number,value:unknown){change(rows.value.map((row,i)=>i===index?value:row));}
async function add(){const index=rows.value.length;if(index>=(props.node.maxItems??Infinity))return;change([...rows.value,brandProfileDefault(props.node.item!)]);await nextTick();const row=rowElements.get(index);if(!props.disabled&&row?.isConnected)row.focus();}
async function remove(index: number) {
  if (props.disabled || props.readOnly || rows.value.length <= (props.node.minItems ?? 0)) return;
  if (props.listItems) listItemKeys.value.splice(index, 1);
  change(rows.value.filter((_, i) => i !== index));
  await nextTick();
  if (document.activeElement === document.body) addButton.value?.focus({preventScroll:true});
}
const optionLabel=(value:string)=>/^h[123]$/.test(value)?`Heading ${value.slice(1)}`:value==='title'?'Title case':value[0]!.toUpperCase()+value.slice(1);
</script>
<template>
 <AcornStack v-if="node.kind==='object'||node.kind==='list'" :role="node.kind==='list'?'group':undefined" :aria-label="node.kind==='list'?path:undefined">
  <AcornHeading v-if="showHeading" size="sm"><component :is="headingTag">{{node.kind==='list'?node.label:path}}</component></AcornHeading>
  <AcornText v-if="error" role="alert"><p>{{error}}</p></AcornText>
  <template v-if="node.kind==='object'"><BrandProfileField v-for="child in children" :key="child.key" :node="child.node" :value="record[child.key]" :path="path+' · '+child.node.label" :depth="depth+1" :disabled="disabled" :read-only="readOnly" :list-items="listItems" @change="editChild(child.key,$event)" /></template>
  <template v-else>
   <AcornText v-if="!rows.length" size="sm" tone="secondary"><p>None yet.</p></AcornText>
   <component :is="listItems ? AcornList : 'div'" v-else>
    <component :is="listItems ? 'ul' : AcornStack" :aria-label="listItems ? path : undefined">
      <component :is="listItems ? 'li' : AcornBox" v-for="(row,index) in rows" :key="listItems ? listItemKeys[index] : index">
        <div :ref="element=>rowRef(element as HTMLElement|null,index)" role="group" :aria-label="path+' '+(index+1)" tabindex="-1">
          <component :is="listItems ? AcornListItem : AcornStack">
            <BrandProfileField :node="node.item!" :value="row" :path="path+' '+(index+1)" :depth="depth+1" :disabled="disabled" :read-only="readOnly" :list-items="listItems" @change="editRow(index,$event)" />
            <AcornButton v-if="!readOnly" :slot="listItems ? 'actions' : undefined" variant="secondary" size="sm"><button type="button" :disabled="disabled||rows.length<=(node.minItems??0)" @click="remove(index)">Remove {{node.item!.label.toLowerCase()}} {{index+1}}</button></AcornButton>
          </component>
        </div>
      </component>
    </component>
   </component>
   <AcornButton v-if="!readOnly" variant="secondary" size="sm"><button ref="addButton" type="button" :disabled="disabled||rows.length>=(node.maxItems??Infinity)" @click="add">Add {{node.item!.label.toLowerCase()}}</button></AcornButton>
  </template>
 </AcornStack>
 <AcornColorPicker v-else-if="node.kind==='color'" mode="defined" :allow-custom="!readOnly" :colors="colorChoices" :value="scalar" controlled size="sm" @color-picker-change-request="selectColor">
   <label :for="colorId"><AcornText size="sm"><span>{{ path }}</span></AcornText></label>
   <input :id="colorId" data-acorn-color-picker-control :disabled="disabled || readOnly" :aria-invalid="error ? 'true' : undefined" />
 </AcornColorPicker>
 <AcornFormField v-else-if="node.kind==='select'" :label="path" :error-message="error"><AcornSelect controlled :value="value===null||value===undefined?'brand-none':String(value)" @select-change-request="select"><select data-acorn-select-control :disabled="disabled||readOnly" :aria-invalid="error?'true':undefined"><option v-if="node.nullable" value="brand-none">Not specified</option><option v-for="option in node.choices" :key="option" :value="option">{{optionLabel(option)}}</option></select></AcornSelect></AcornFormField>
 <AcornInput v-else-if="node.kind==='integer'"><AcornFormField :label="fieldLabel" :error-message="error"><input type="number" :aria-required="required?'true':undefined" :value="typeof value==='number'&&Number.isFinite(value)?value:''" :min="node.min" :max="node.max" step="1" :disabled="disabled||readOnly" :aria-invalid="error?'true':undefined" @input="number" /></AcornFormField></AcornInput>
 <AcornTextArea v-else-if="node.multiline"><AcornFormField :label="fieldLabel" :error-message="error" layout="vertical"><textarea :aria-required="required?'true':undefined" :placeholder="readOnly ? undefined : node.placeholder" :value="scalar" :maxlength="node.maxLength" :disabled="disabled||readOnly" :aria-invalid="error?'true':undefined" rows="5" @input="text" /></AcornFormField></AcornTextArea>
 <AcornInput v-else><AcornFormField :label="fieldLabel" :error-message="error"><input type="text" :aria-required="required?'true':undefined" :inputmode="node.http?'url':undefined" :placeholder="readOnly ? undefined : node.placeholder" :value="scalar" :maxlength="node.maxLength" :disabled="disabled||readOnly" :aria-invalid="error?'true':undefined" autocomplete="off" @input="text" /></AcornFormField></AcornInput>
</template>
