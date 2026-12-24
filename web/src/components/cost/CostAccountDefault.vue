<script setup lang="ts">
import LoadingStatus from "../LoadingStatus.vue";
import {computed,ref,watch} from 'vue';
import {AcornBox,AcornButton,AcornContentSection,AcornForm,AcornFormField,AcornInput,AcornStack,AcornTooltip} from '@es-agentflow/acorn-ui-vue';
import {AcornHeading,AcornText} from '../AcornTypography';
import type {CostTemplate} from '../../lib/cost-template';
import type {CostReadStatus} from '../../lib/cost-requests';
import type {CostMutation} from '../../lib/cost-mutations';
const props=defineProps<{template:CostTemplate|null;status:CostReadStatus;error:string|null;canEdit:boolean;mutation:CostMutation<CostTemplate>;message:string|null}>();
const emit=defineEmits<{save:[value:string];check:[];reconcile:[];retry:[]}>();
const draft=ref(''),dirty=ref(false),validation=ref<string|null>(null),input=ref<HTMLInputElement|null>(null);
const busy=computed(()=>['writing','confirming'].includes(props.mutation.phase.value)),unresolved=computed(()=>['unknown','conflict'].includes(props.mutation.phase.value));
watch(()=>[props.template,props.message]as const,([saved,message])=>{if(saved&&(!dirty.value||message?.startsWith('Account default saved.'))){draft.value=saved.document.monthly_cap_usd;dirty.value=false;validation.value=null;}},{immediate:true});
function submit(){if(!props.canEdit||!props.template||busy.value||unresolved.value)return;const value=draft.value.trim();if(!value||!Number.isFinite(Number(value))||Number(value)<.01){validation.value='Enter a default of at least $0.01.';input.value?.focus();return;}validation.value=null;emit('save',value);}
</script>
<template>
 <section role="region" aria-label="Default budget for each account"><AcornContentSection layout="stacked" body-surface="framed"><AcornHeading slot="heading" size="lg"><h2>Default budget for each account</h2></AcornHeading><AcornText slot="description" size="sm" tone="secondary"><p>This default applies to all shared HQ budgets, including new ones. Child accounts use the shared budget unless they have their own.</p></AcornText><AcornBox><AcornStack>
  <LoadingStatus v-if="status==='loading'" message="Loading account default…" />
  <template v-else-if="status==='error'"><AcornText size="sm" role="alert"><p>Account default unavailable. {{error}}</p></AcornText><AcornButton variant="secondary" size="sm"><button type="button" @click="emit('retry')">Retry account default</button></AcornButton></template>
  <AcornText v-else-if="status==='unavailable'" size="sm"><p>Account defaults are unavailable in this workspace.</p></AcornText>
  <template v-else-if="template">

   <AcornText v-if="mutation.phase.value==='rejected'" size="sm" role="alert"><p>{{mutation.error.value}}</p></AcornText>
   <template v-if="mutation.phase.value==='conflict'"><AcornText size="sm" role="alert"><p>Account default changed. Reload the saved default before saving.</p></AcornText><AcornButton variant="secondary" size="sm"><button type="button" @click="emit('reconcile')">Reload saved default</button></AcornButton></template>
   <template v-if="mutation.phase.value==='unknown'"><AcornText size="sm" role="alert"><p>We couldn’t confirm the change. Check the saved default before editing again.</p></AcornText><AcornButton variant="secondary" size="sm"><button type="button" @click="emit('check')">Check saved default</button></AcornButton></template>
   <AcornText v-if="message" size="sm" role="status"><p>{{message}}</p></AcornText>
   <span v-if="busy" class="sr-only" role="status">{{mutation.phase.value==='writing'?'Saving account default…':'Checking saved account default…'}}</span>
   <AcornForm layout="vertical" control-size="sm"><form @submit.prevent="submit"><AcornStack>
    <AcornInput><AcornFormField label="Default monthly budget for each account in USD (required)" :error-message="validation||''"><input ref="input" v-model="draft" type="text" inputmode="decimal" placeholder="e.g. 100.00" aria-required="true" :aria-invalid="validation?'true':undefined" :disabled="!canEdit||busy||unresolved" @input="dirty=true;validation=null"></AcornFormField></AcornInput>
    <AcornTooltip><AcornButton variant="primary" size="sm" :loading="busy"><button type="submit" :disabled="busy||unresolved" :aria-disabled="!canEdit ? 'true' : undefined">Save account default</button></AcornButton><template #content><span>{{!canEdit ? 'This account default is read-only.' : ''}}</span></template></AcornTooltip>
   </AcornStack></form></AcornForm>
  </template>
 </AcornStack></AcornBox></AcornContentSection></section>
</template>
