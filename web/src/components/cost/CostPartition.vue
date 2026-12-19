<script setup lang="ts">
import LoadingStatus from "../LoadingStatus.vue";
import {computed} from 'vue';
import {AcornBox,AcornButton,AcornContentSection,AcornStack} from '@esconsulting-io/acorn-ui-vue';
import {AcornHeading,AcornText} from '../AcornTypography';
import type {CostBudget,CostHost,CostPolicy} from '../../lib/cost';
import type {CostReadStatus} from '../../lib/cost-requests';
import type {CostMutation} from '../../lib/cost-mutations';
import {costPartitionAction,isCostAccountPooled,type CostPartitionConfirmation,type CostPartitionFields} from '../../lib/cost-partition';
const props=defineProps<{host:CostHost;policy:CostPolicy|null;budget:CostBudget|null;policyStatus:CostReadStatus;budgetStatus:CostReadStatus;canEdit:boolean;mutation:CostMutation<CostPartitionConfirmation>;message:string|null;reportingStatus:CostReadStatus}>();
const emit=defineEmits<{update:[fields:CostPartitionFields];check:[];reconcile:[];retry:[]}>();
const busy=computed(()=>['writing','confirming'].includes(props.mutation.phase.value)),unresolved=computed(()=>['unknown','conflict'].includes(props.mutation.phase.value));
const loaded=computed(()=>props.policyStatus==='ready'&&props.budgetStatus==='ready'&&props.policy&&props.budget);
const action=computed(()=>loaded.value?costPartitionAction(props.host,props.policy!,props.budget!):null);
const description=computed(()=>{
 if(props.host.target?.subject_type==='hq_pool'){
  return props.policy?.poolEnabled===false
   ? 'Child accounts don’t use this HQ budget.'
   : 'Child accounts share this HQ budget unless they have their own.';
 }
 return props.policy&&props.budget&&isCostAccountPooled(props.host,props.policy,props.budget)
  ? 'This account spends from the shared HQ budget. Reports still show its spending separately.'
  : 'This account uses its own budget.';
});
</script>
<template>
 <section role="region" aria-label="Budget sharing"><AcornContentSection layout="stacked" body-surface="framed"><AcornHeading slot="heading" size="lg"><h2>Budget sharing</h2></AcornHeading><AcornText slot="description" size="sm" tone="secondary"><p>Choose whether accounts share the HQ budget or use their own.</p></AcornText><AcornBox><AcornStack>
  <LoadingStatus v-if="policyStatus==='loading'||budgetStatus==='loading'" message="Loading budget sharing…" />
  <template v-else-if="!loaded"><AcornText size="sm" role="alert"><p>Budget sharing unavailable.</p></AcornText><AcornButton variant="secondary" size="sm"><button type="button" @click="emit('retry')">Retry budget sharing</button></AcornButton></template>
  <template v-else-if="action">
   <AcornText size="sm"><p>{{description}}</p></AcornText>
   <AcornText v-if="mutation.phase.value==='rejected'" size="sm" role="alert"><p>{{mutation.error.value}}</p></AcornText>
   <template v-if="mutation.phase.value==='conflict'"><AcornText size="sm" role="alert"><p>Budget sharing changed. Reload the saved settings before editing again.</p></AcornText><AcornButton variant="secondary" size="sm"><button type="button" @click="emit('reconcile')">Reload budget sharing</button></AcornButton></template>
   <template v-if="mutation.phase.value==='unknown'"><AcornText size="sm" role="alert"><p>We couldn’t confirm which budget this account uses. Check the saved setup before editing again.</p></AcornText><AcornButton variant="secondary" size="sm"><button type="button" @click="emit('check')">Check budget sharing</button></AcornButton></template>
   <AcornText v-if="busy" size="sm" role="status"><p>{{mutation.phase.value==='writing'?'Updating budget sharing…':'Checking budget sharing…'}}</p></AcornText>
   <AcornText v-if="message" size="sm" role="status"><p>{{message}}</p></AcornText>
   <AcornText v-if="mutation.phase.value==='confirmed'&&reportingStatus==='error'" size="sm" role="alert"><p>Cost reporting is unavailable.</p></AcornText>
   <AcornButton variant="secondary" size="sm" :loading="busy"><button type="button" :disabled="!canEdit||busy||unresolved" @click="emit('update',action.fields)">{{action.label}}</button></AcornButton>
  </template>
 </AcornStack></AcornBox></AcornContentSection></section>
</template>
