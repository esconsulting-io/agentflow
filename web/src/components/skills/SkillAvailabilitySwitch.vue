<script setup lang="ts">
import {ref,onMounted} from 'vue';
import ResourceAvailability from "../tables/ResourceAvailability.vue";
import type {SkillsRecord} from '../../lib/skills';
const props=defineProps<{record:SkillsRecord;disabled:boolean;restore?:boolean;disabledReason?:string}>();
const emit=defineEmits<{request:[record:SkillsRecord,source:HTMLElement,value:boolean|null];restored:[];ready:[record:SkillsRecord,source:HTMLElement]}>();
const editor=ref<InstanceType<typeof ResourceAvailability>>();
onMounted(()=>{
 const trigger=editor.value?.trigger;
 if(!trigger)return;
 if(props.restore){trigger.focus({preventScroll:true});emit('restored');}
 emit('ready',props.record,trigger);
});
</script>
<template>
 <ResourceAvailability ref="editor" :name="record.name" impact="Changes apply to downstream scopes that inherit this setting. Existing agent assignments remain in place." :enabled="record.available" :source="record.availabilitySource"
   :disabled="disabled" :reason="disabledReason" @save="(value,source)=>emit('request',record,source,value)" />
</template>
