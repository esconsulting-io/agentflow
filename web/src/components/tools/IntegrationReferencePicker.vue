<script setup lang="ts">
import { tableColumns, vResponsiveColumns } from '../tables/responsive-columns';
import {AcornButton,AcornContentSection,AcornLoadingIndicator,AcornStack,AcornTable} from '@esconsulting-io/acorn-ui-vue';
import {AcornHeading,AcornText} from '../AcornTypography';
import type {IntegrationReferencesView} from '../../composables/useIntegrationReferences';
import {integrationAuthLabel} from '../../lib/integration-settings';
import IntegrationReference from './IntegrationReference.vue';
import TableRecordIdentity from '../tables/TableRecordIdentity.vue';
defineProps<{view:IntegrationReferencesView}>();
defineEmits<{select:[id:string];create:[source:HTMLButtonElement];retry:[]}>();
</script>
<template>
 <AcornContentSection role="region" aria-label="Saved integrations"><AcornHeading slot="heading" size="sm"><h3>Saved integrations</h3></AcornHeading><AcornStack>
  <AcornText size="sm"><p>Select a saved integration to see how to use it in your tool.</p></AcornText>
  <AcornButton v-if="view.canCreate" variant="secondary" size="sm"><button type="button" @click="$emit('create',$event.currentTarget as HTMLButtonElement)">New integration</button></AcornButton>
  <div v-if="view.state==='loading'" aria-busy="true"><AcornLoadingIndicator aria-hidden="true"/><AcornText size="sm"><p>Loading saved integrations…</p></AcornText></div>
  <template v-else-if="view.state==='error'"><AcornText size="sm" role="alert"><p>{{view.error}}</p></AcornText><AcornButton variant="secondary" size="sm"><button type="button" @click="$emit('retry')">Retry integrations</button></AcornButton></template>
  <AcornText v-else-if="view.state==='unavailable'" size="sm"><p>Saved integration references are unavailable in this workspace.</p></AcornText>
  <template v-else-if="view.state==='ready'&&!view.records.length"><AcornHeading size="sm"><h4>No integrations yet</h4></AcornHeading><AcornText size="sm"><p>{{view.canCreate?'Choose New integration to configure your API.':'Ask an admin to add an integration.'}} Keep API keys out of your tool code.</p></AcornText></template>
  <AcornTable identity-size="compact" v-else-if="view.records.length"><table v-responsive-columns="tableColumns.integrationReferences" aria-label="Saved integration references"><thead><tr><th scope="col">Integration</th><th scope="col">Authentication</th></tr></thead><tbody><tr v-for="record in view.records" :key="record.id"><th scope="row"><TableRecordIdentity :name="record.display_name" icon="page.tools" :action-label="'Select '+record.display_name" :aria-pressed="view.selected?.id===record.id" @activate="$emit('select',record.id)" /></th><td>{{integrationAuthLabel(record.auth_scheme)}}</td></tr></tbody></table></AcornTable>
  <AcornText v-if="view.selected" size="sm"><p>Selected integration: {{view.selected.slug??view.selected.id}}. Use this reference in your tool.</p></AcornText>
 </AcornStack></AcornContentSection>
 <IntegrationReference v-if="view.selected" :record="view.selected"/>
</template>
