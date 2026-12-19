<script setup lang="ts">
import {AcornButton,AcornCheckbox,AcornContentSection,AcornForm,AcornInformationList,AcornStack} from '@esconsulting-io/acorn-ui-vue';
import type {IntegrationTestRequest} from '../../lib/integration-testing';
import {AcornHeading,AcornText} from '../AcornTypography';
defineProps<{request:IntegrationTestRequest;reviewed:boolean;busy:boolean;pendingSave:boolean;editable:boolean;available:boolean;descriptionId:string}>();
defineEmits<{reviewed:[value:boolean];resolve:[]}>();
</script>
<template>
 <AcornContentSection role="region" aria-label="Unconfirmed connection test">
  <AcornHeading slot="heading" size="sm"><h3>Connection test result unknown</h3></AcornHeading>
  <AcornStack>
   <AcornText size="sm"><p :id="descriptionId">{{pendingSave?'Choose Check saved integration to finish checking the save. Then check the API’s request logs for the previous test.':editable?'You can edit and save settings. Before another test, check the API’s request logs.':'Before another test, an admin must check the API’s request logs.'}}</p></AcornText>
    <AcornInformationList><dl><div><dt>Integration reference</dt><dd>{{request.reference}}</dd></div><div v-if="request.url"><dt>API URL at test time</dt><dd>{{request.url}}</dd></div><div v-if="request.startedAt"><dt>Test started</dt><dd><time :datetime="request.startedAt">{{new Date(request.startedAt).toLocaleString()}}</time></dd></div></dl></AcornInformationList>
    <AcornText size="sm"><p>Confirm the previous request finished or did not reach the API before allowing a new test. This step does not confirm connection success or send a request.</p></AcornText>
    <AcornForm v-if="available" layout="vertical" control-size="sm"><form @submit.prevent="$emit('resolve')"><fieldset class="integration-fields" :disabled="busy||pendingSave"><legend class="sr-only">Review the connection test</legend><AcornStack>
     <AcornCheckbox><label><input type="checkbox" :checked="reviewed" :aria-describedby="descriptionId" @change="$emit('reviewed',($event.target as HTMLInputElement).checked)">I checked the API logs and it is safe to send a new test.</label></AcornCheckbox>
     <AcornButton variant="secondary"><button type="submit" :disabled="busy||pendingSave||!reviewed">Allow a new test</button></AcornButton>
    </AcornStack></fieldset></form></AcornForm>
    <AcornText v-else size="sm"><p>An admin with connection-test access can review this request.</p></AcornText>
  </AcornStack>
 </AcornContentSection>
</template>
