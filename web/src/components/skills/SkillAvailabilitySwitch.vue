<script setup lang="ts">
import {ref,onMounted} from 'vue';
import {AcornSwitch} from '@esconsulting-io/acorn-ui-vue';
import type {SkillsRecord} from '../../lib/skills';
const props=defineProps<{record:SkillsRecord;disabled:boolean;restore?:boolean;disabledReason?:string}>();
const emit=defineEmits<{request:[record:SkillsRecord,source:HTMLInputElement];restored:[];ready:[record:SkillsRecord,source:HTMLInputElement]}>();
const input=ref<HTMLInputElement|null>(null);
function change(event:Event){const source=event.currentTarget as HTMLInputElement;source.checked=props.record.available;if(!props.disabled)emit('request',props.record,source);}
onMounted(()=>{if(props.restore){input.value?.focus({preventScroll:true});emit('restored');}if(input.value)emit('ready',props.record,input.value);});
</script>
<template><AcornSwitch size="sm"><input ref="input" type="checkbox" role="switch" :aria-label="`Available: ${record.name}`" :aria-description="disabledReason" :checked="record.available" :disabled="disabled" @change="change" /></AcornSwitch></template>
